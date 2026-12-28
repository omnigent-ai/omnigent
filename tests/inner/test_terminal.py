"""Unit tests for :mod:`omnigent.inner.terminal`."""

from __future__ import annotations

import asyncio
import errno
import itertools
import json
import logging
import os
import shlex
import shutil
import ssl
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

import omnigent.inner.terminal as terminal_mod
import omnigent.util.tmux_compat as tmux_compat
from omnigent.errors import ErrorCategory, ErrorImpact, classify_exception
from omnigent.harnesses.diagnostics import sanitize_diagnostic_text
from omnigent.inner.claude_model_access import ClaudeModelAccess
from omnigent.inner.datamodel import (
    GitSshBinding,
    OSEnvSandboxSpec,
    OSEnvSpec,
    TcpEgressRoute,
    TerminalEnvSpec,
)
from omnigent.inner.sandbox import SandboxPolicy
from omnigent.inner.terminal import (
    TerminalInstance,
    _apply_utf8_locale_default,
    _has_utf8_locale,
    _is_utf8_locale_value,
    create_terminal_instance,
)
from omnigent.inner.terminal_lifecycle import (
    TERMINAL_INSTANCE_ID_ENV,
    TERMINAL_LAUNCH_ID_ENV,
    TERMINAL_LAUNCH_SESSION_ID_ENV,
)
from omnigent.native import owner_claim
from omnigent.runner.identity import RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR
from omnigent.runner.resource_registry import trim_terminal_output
from tests._helpers.egress_ca import prepare_isolated_egress_ca
from tests._helpers.live_server import terminate_process
from tests._helpers.stdio_jsonrpc import read_json_line


@dataclass
class _SuccessfulProcess:
    """
    Minimal subprocess stand-in for :meth:`TerminalInstance.launch`.

    :param returncode: Process exit status, e.g. ``0`` for success.
    """

    returncode: int = 0

    async def communicate(self) -> tuple[bytes, bytes]:
        """
        Return empty stdout and stderr.

        :returns: ``(stdout, stderr)`` byte strings from the fake process.
        """
        return b"", b""


def contains_subsequence(values: list[str], expected: list[str]) -> bool:
    """
    Return whether *expected* appears contiguously in *values*.

    :param values: Full argv list, e.g. ``["tmux", "set-option"]``.
    :param expected: Expected contiguous argv slice, e.g.
        ``["set-option", "-sq", "extended-keys", "on"]``.
    :returns: ``True`` when the expected slice appears in order.
    """
    if not expected:
        return True
    last_start = len(values) - len(expected)
    return any(
        values[index : index + len(expected)] == expected for index in range(last_start + 1)
    )


def test_threaded_idle_watcher_notifies_idle_listeners_until_removed(tmp_path: Path) -> None:
    """
    Idle listeners hear the pane go quiet, without an ``on_idle`` callback.

    The Codex hook-review mirror waits on this edge after its startup window.
    A removed listener must not be called.

    :param tmp_path: Temporary directory used for placeholder tmux paths.
    """
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    kept_fired = threading.Event()
    removed_fired = threading.Event()
    # Fake the tmux boundary; the real capture parses the list-panes header.
    instance._tmux_output_sync = (  # type: ignore[method-assign]
        lambda *_args: "0 0\nidle screen\n"
    )
    remove = instance.add_idle_listener(removed_fired.set)
    remove()
    instance.add_idle_listener(kept_fired.set)

    instance.start_idle_watcher_thread(
        on_exit=lambda: None,
        poll_interval_s=0.01,
        idle_threshold_s=0.0,
    )
    try:
        assert kept_fired.wait(timeout=2.0)
        assert not removed_fired.is_set()
    finally:
        instance._stop_idle_watcher_thread()


def test_threaded_idle_watcher_listener_hears_a_repaint_that_settles_after_client_interaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A review drawn during a client interaction still reaches the idle listeners.

    The Codex hook-review mirror waits on the pane-quiet listener after its
    startup window. The review lands inside the client-interaction window, so
    user-facing ``on_idle`` and ``on_activity`` stay suppressed, but the
    listener must still hear the pane settle. Only the clock and the tmux
    output are faked.

    :param tmp_path: Temporary directory used for placeholder tmux paths.
    :param monkeypatch: Pytest fixture that fakes the monotonic clock.
    """
    # Pin the base poll cadence so each scripted tick is one fake step.
    monkeypatch.setenv(terminal_mod._IDLE_POLL_BACKOFF_ENV_VAR, "0")
    clock = {"now": 1000.0}
    monkeypatch.setattr(terminal_mod, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    instance = _idle_watch_instance(tmp_path)
    idle_frame = "idle prompt\n"
    review_frame = "Hook review: approve this hook?\n"
    ticks = {"n": 0}
    idle_edges: list[str] = []
    activity_edges: list[str] = []
    listener_edges: list[str] = []
    second_listener_edge = threading.Event()

    def _listener() -> None:
        listener_edges.append("quiet")
        if len(listener_edges) == 2:
            second_listener_edge.set()

    def _tmux_output(*_args: str) -> str:
        # Each tick advances the clock half a second. A client interacts at
        # tick 10; the review is drawn at tick 11, 0.5 s later (inside the
        # 0.75 s window), and the pane then stays unchanged.
        tick = ticks["n"]
        ticks["n"] += 1
        clock["now"] += 0.5
        if tick == 10:
            instance.note_client_interaction()
        return f"0 0\n{review_frame if tick >= 11 else idle_frame}"

    instance._tmux_output_sync = _tmux_output  # type: ignore[method-assign]
    instance.add_idle_listener(_listener)
    instance.start_idle_watcher_thread(
        on_idle=lambda: idle_edges.append("idle"),
        on_activity=lambda: activity_edges.append("activity"),
        poll_interval_s=0.01,
        idle_threshold_s=2.0,
    )
    try:
        assert second_listener_edge.wait(timeout=2.0), (
            "the idle listener never heard the pane settle after the suppressed review"
        )
    finally:
        instance._stop_idle_watcher_thread()
    # The suppressed repaint is not user-facing activity, and ``on_idle``
    # fired once for the initial idle episode and never re-fired.
    assert idle_edges == ["idle"]
    assert activity_edges == []
    assert listener_edges == ["quiet", "quiet"]


def test_threaded_idle_watcher_reports_terminal_exit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """
    The threaded watcher reports tmux disappearance instead of exiting silently.

    :param tmp_path: Temporary directory used for placeholder tmux paths.
    """
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    exited = threading.Event()

    instance._capture_pane_state_or_none = lambda: None  # type: ignore[method-assign]
    instance._tmux_session_exists_sync = lambda: False  # type: ignore[method-assign]

    instance.start_idle_watcher_thread(
        on_exit=exited.set,
        poll_interval_s=0.01,
    )

    assert exited.wait(timeout=1.0)
    assert instance.running is False
    # An exit the callback classifies is a WARNING, so select the exit log by
    # message; these assertions are about its diagnostics payload.
    reports = [r for r in caplog.records if "tmux unavailable after" in r.getMessage()]
    assert len(reports) == 1
    assert reports[0].event_name == "terminal_unavailable"
    assert reports[0].attributes["terminal_instance_id"] == instance.diagnostic_id
    assert reports[0].attributes["consecutive_probe_failures"] == 3
    assert reports[0].attributes["pane_output_seen"] is False
    assert reports[0].attributes["shutdown_requested"] is False


async def test_async_idle_watcher_logs_correlated_probe_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
        keep_alive_after_exit=True,
    )
    instance._remember_pane_snapshot("private-terminal-output")

    async def fail_probe(*args: str) -> str:
        raise RuntimeError("no server running")

    async def session_missing() -> bool:
        return False

    monkeypatch.setattr(instance, "_tmux_output", fail_probe)
    monkeypatch.setattr(instance, "_tmux_session_exists_async", session_missing)
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_INTERVAL_SECONDS", 0.001)
    await asyncio.wait_for(instance._idle_watch_loop(lambda: None), timeout=1.0)

    records = [record for record in caplog.records if record.name == terminal_mod.__name__]
    assert len(records) == 4
    assert {record.attributes["terminal_instance_id"] for record in records} == {
        instance.diagnostic_id
    }
    attributes = records[-1].attributes
    assert attributes["consecutive_probe_failures"] == 3
    assert attributes["keep_alive_after_exit"] is True
    assert attributes["pane_output_seen"] is True
    assert attributes["last_capture_age_ms"] >= 0
    assert "private-terminal-output" not in str(attributes)
    assert str(tmp_path) not in str(attributes)


def test_threaded_idle_watcher_keeps_last_pane_text_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The exit callback can still report the last pane text after tmux disappears.

    :param tmp_path: Temporary directory used for placeholder tmux paths.
    """
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    exited = threading.Event()
    snapshots = iter(["\x1b[31mstartup failed\x1b[0m\ntry config", None, None, None])

    def _capture() -> tuple[bool, str] | None:
        # A live-pane capture, then tmux "gone"; the fold reports both the
        # live/dead state and the snapshot in one call.
        snap = next(snapshots)
        return None if snap is None else (False, snap)

    instance._capture_pane_state_or_none = _capture  # type: ignore[method-assign]
    instance._tmux_session_exists_sync = lambda: False  # type: ignore[method-assign]

    instance.start_idle_watcher_thread(
        on_exit=exited.set,
        poll_interval_s=0.01,
    )

    try:
        assert exited.wait(timeout=1.0)
        assert instance.last_pane_text() == "startup failed\ntry config"
    finally:
        instance._stop_idle_watcher_thread()


@pytest.mark.parametrize(
    ("captured", "expected"),
    [
        ("0 10000\nfirst error\nlater detail\n", "first error\nlater detail"),
        ("100 10000\nfirst error\nlater detail\n", "first error\nlater detail"),
        ("101 10000\npartialcredential\nlater detail\n", "later detail"),
        ("101 10000\npartialcredential", None),
        ("99 101\npartialcredential\nlater detail\n", "later detail"),
        ("0 0\npartialcredential\nlater detail\n", "later detail"),
        ("unknown\npartialcredential\nlater detail\n", None),
        ("\npartialcredential\nlater detail\n", None),
        ("-1 10000\npartialcredential\n", None),
        ("0 -1\npartialcredential\n", None),
        ("0 10000 extra\npartialcredential\n", None),
        ("partialcredential", None),
    ],
)
def test_exit_history_omits_potentially_incomplete_leading_records(
    tmp_path: Path, captured: str, expected: str | None
) -> None:
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )
    instance._remember_pane_snapshot("unsafe visible credential continuation")

    instance._remember_exit_snapshot(captured)

    assert (instance._last_exit_snapshot is None) == (expected is None)
    assert instance.last_exit_text() == expected
    assert instance.last_pane_text() == "unsafe visible credential continuation"


def test_missing_exit_history_does_not_use_partial_visible_record(tmp_path: Path) -> None:
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )
    instance._remember_pane_snapshot("unsafe visible credential continuation")

    assert instance._last_exit_snapshot is None
    assert instance.last_exit_text() is None
    assert instance.last_pane_text() == "unsafe visible credential continuation"


@pytest.mark.parametrize(
    "banner",
    [
        "Pane is dead (status 2, Wed Sep 23 12:00:00 2026)",
        "Pane is dead (signal term, Wed Sep 23 12:00:00 2026)",
        "Pane is dead (status",
        "Pane is dead (signal",
    ],
)
@pytest.mark.parametrize("padding", ["", "\n" * 80, " \t\n" * 80], ids=["none", "blank", "space"])
def test_exit_text_removes_only_padding_before_dead_pane_banner(
    tmp_path: Path, banner: str, padding: str
) -> None:
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )
    raw = (
        "\x1b[31merror: synthetic startup failure\x1b[0m\n\n"
        "usage: preserve this spacing\n" + padding + f"\x1b[7m{banner}\x1b[0m\n\n"
    )
    instance._remember_exit_snapshot("0 10000\n" + raw)
    instance._remember_pane_snapshot(raw)
    visible_before = instance.last_pane_text()

    assert instance.last_exit_text() == (
        "error: synthetic startup failure\n\nusage: preserve this spacing\n" + banner
    )
    assert instance._last_exit_snapshot == raw
    assert instance._last_pane_snapshot == raw
    assert instance.last_pane_text() == visible_before


@pytest.mark.parametrize(
    "text",
    [
        "startup error\n\n\napplication footer",
        "startup error\n\n\nlog: Pane is dead (status 2)",
        "startup error\n\n\nPane is dead (status 2)\n\napplication footer",
        "startup error\n\n\nPane is",
    ],
)
def test_exit_text_preserves_non_banner_padding(tmp_path: Path, text: str) -> None:
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )
    instance._remember_exit_snapshot("0 10000\n" + text)

    assert instance.last_exit_text() == text
    assert instance._last_exit_snapshot == text


@pytest.mark.parametrize("capture", ["async", "sync"])
async def test_failed_exit_history_capture_does_not_fall_back_to_partial_visible_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capture: str
) -> None:
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )
    instance._remember_pane_snapshot("unsafe visible credential continuation")

    def fail(*_args: str) -> NoReturn:
        raise RuntimeError("tmux target gone")

    monkeypatch.setattr(instance, "_tmux_output", AsyncMock(side_effect=fail))
    monkeypatch.setattr(instance, "_tmux_output_sync", fail)
    if capture == "async":
        await instance._capture_exit_snapshot()
    else:
        instance._capture_exit_snapshot_sync()

    assert instance._last_exit_snapshot is None
    assert instance.last_exit_text() is None
    assert instance.last_pane_text() == "unsafe visible credential continuation"


@pytest.mark.parametrize("duplicate_path", ["async", "sync"])
@pytest.mark.parametrize(
    "duplicate_result",
    [
        None,
        "0 10000\n",
        "0 10000\n \n\t\n",
        "0 10000\n\x1b[31m\x1b[0m\n",
        "unknown bounds\nunsafe partial credential",
        "101 10000\nunsafe partial credential",
    ],
    ids=["failure", "empty", "whitespace", "ansi_only", "malformed", "clipped_record"],
)
async def test_duplicate_exit_capture_preserves_good_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    duplicate_path: str,
    duplicate_result: str | None,
) -> None:
    """A competing capture cannot erase a safe snapshot while its producer returns."""
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )
    instance._remember_exit_status("1 2")
    instance._remember_pane_snapshot("unsafe visible credential continuation")
    diagnostic = "error: unexpected argument '--invalid' found"
    good_capture = f"0 10000\n{diagnostic}\n"
    published = threading.Event()
    finish_primary = threading.Event()
    duplicate_started = threading.Event()
    finish_duplicate = threading.Event()
    original_remember = instance._remember_exit_snapshot

    def remember(captured: str) -> None:
        original_remember(captured)
        if captured == good_capture:
            published.set()
            assert finish_primary.wait(5)

    def duplicate_output() -> str:
        if duplicate_result is None:
            raise RuntimeError("tmux removed during cleanup")
        return duplicate_result

    sync_calls = 0

    def output_sync(*_args: str) -> str:
        nonlocal sync_calls
        sync_calls += 1
        if sync_calls == 1:
            return good_capture
        duplicate_started.set()
        assert finish_duplicate.wait(5)
        return duplicate_output()

    async def output_async(*_args: str) -> str:
        duplicate_started.set()
        assert await asyncio.to_thread(finish_duplicate.wait, 5)
        return duplicate_output()

    monkeypatch.setattr(instance, "_remember_exit_snapshot", remember)
    monkeypatch.setattr(instance, "_tmux_output_sync", output_sync)
    monkeypatch.setattr(instance, "_tmux_output", output_async)
    primary = asyncio.create_task(asyncio.to_thread(instance._capture_exit_snapshot_sync))
    duplicate: asyncio.Task[None] | None = None
    try:
        assert await asyncio.to_thread(published.wait, 5)
        assert instance.last_exit_text() == diagnostic
        assert not primary.done()
        duplicate = asyncio.create_task(
            instance._capture_exit_snapshot()
            if duplicate_path == "async"
            else asyncio.to_thread(instance._capture_exit_snapshot_sync)
        )
        assert await asyncio.to_thread(duplicate_started.wait, 5)
        assert instance.last_exit_text() == diagnostic
        finish_primary.set()
        await primary
        finish_duplicate.set()
        await duplicate
        assert instance.last_exit_text() == diagnostic
    finally:
        finish_primary.set()
        finish_duplicate.set()
        await asyncio.gather(primary, *([duplicate] if duplicate is not None else []))


def test_client_interaction_within_reports_recency(tmp_path: Path) -> None:
    """
    No interaction ever reads False; a fresh stamp reads True only inside the window.
    """
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )

    assert not instance.client_interaction_within(60.0)
    instance.note_client_interaction()
    assert instance.client_interaction_within(60.0)
    assert not instance.client_interaction_within(0.0)


def test_tmux_gone_diagnostics_summarizes_available_signals(tmp_path: Path) -> None:
    """The exit-diagnostics summary folds in every signal it has."""
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )

    # With nothing recorded yet it still states the baseline both ways.
    baseline = instance._tmux_gone_diagnostics()
    assert "no web client interaction observed" in baseline
    assert "last pane: <none captured>" in baseline

    instance._last_capture_probe_error = "tmux command failed (rc=1): no server running on /tmp/x"
    instance._last_session_probe_error = "tmux command failed (rc=1): no server running on /tmp/x"
    instance._last_exit_status = 137
    instance._remember_pane_snapshot("\x1b[31mSegmentation fault\x1b[0m")
    instance.note_client_interaction()

    summary = instance._tmux_gone_diagnostics()
    assert "last capture error: tmux command failed (rc=1): no server running" in summary
    assert "has-session said: tmux command failed (rc=1): no server running" in summary
    assert "pane exit status: 137" in summary
    assert "since web client interaction" in summary
    assert "last pane tail:" in summary and "Segmentation fault" in summary


def test_tmux_unavailable_log_carries_the_cause(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The 'tmux unavailable' exit log names why: probe stderr + pane tail.

    Drives the real capture/has-session helpers (both failing) so the log
    proves the probe errors are recorded and surfaced, not just formattable.
    """
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )

    def _fail(*_args: str) -> str:
        # The has-session stderr distinguishing a whole-server death.
        raise RuntimeError("tmux command failed (rc=1): no server running on /tmp/x/default")

    instance._tmux_output_sync = _fail  # type: ignore[method-assign]
    instance._remember_pane_snapshot("running build...\nTraceback (most recent call last): boom")
    instance.note_client_interaction()
    exited = threading.Event()

    with caplog.at_level(logging.WARNING, logger=terminal_mod.__name__):
        instance.start_idle_watcher_thread(on_exit=exited.set, poll_interval_s=0.01)
        assert exited.wait(timeout=2.0)

    unavailable = [
        record.getMessage()
        for record in caplog.records
        if "tmux unavailable after" in record.getMessage()
    ]
    assert unavailable, "expected a 'tmux unavailable' log"
    message = unavailable[0]
    assert "no server running" in message  # has-session stderr → whole-server death
    assert "since web client interaction" in message
    assert "Traceback" in message  # last pane tail carried into the exit log


def _watcher_instance(tmp_path: Path, name: str) -> TerminalInstance:
    """A TerminalInstance whose tmux probes all fail, as if the server is gone."""
    instance = TerminalInstance(
        name=name,
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )

    def _fail(*_args: str) -> str:
        raise RuntimeError("tmux command failed (rc=1): no server running on /tmp/x/default")

    instance._tmux_output_sync = _fail  # type: ignore[method-assign]
    return instance


def test_tmux_unavailable_is_a_warning_when_the_exit_is_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A managed terminal ending takes its private server with it.

    The exit callback publishes the classified exit (status + whether the
    session was idle), so this probe's detection is not itself a failure.
    """
    instance = _watcher_instance(tmp_path, "codex")
    exited = threading.Event()

    with caplog.at_level(logging.WARNING, logger=terminal_mod.__name__):
        instance.start_idle_watcher_thread(on_exit=exited.set, poll_interval_s=0.01)
        assert exited.wait(timeout=2.0)

    unavailable = [r for r in caplog.records if "tmux unavailable after" in r.getMessage()]
    assert unavailable, "expected a 'tmux unavailable' log"
    assert [r.levelno for r in unavailable] == [logging.WARNING], (
        "an exit the callback reports must not also be logged as an ERROR"
    )
    # The structured event records which path classified the exit.
    assert unavailable[0].attributes["exit_callback_present"] is True  # type: ignore[attr-defined]


def test_tmux_unavailable_stays_an_error_without_an_exit_callback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """With no callback to publish the exit, this log is the only report.

    Mirrors the activity-only watcher the tool-dispatch attach path starts.
    """
    instance = _watcher_instance(tmp_path, "codex")

    with caplog.at_level(logging.WARNING, logger=terminal_mod.__name__):
        instance.start_idle_watcher_thread(on_activity=lambda: None, poll_interval_s=0.01)
        deadline = time.monotonic() + 2.0
        while instance.running and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not instance.running, "watcher never declared tmux gone"

    unavailable = [r for r in caplog.records if "tmux unavailable after" in r.getMessage()]
    assert unavailable, "expected a 'tmux unavailable' log"
    assert unavailable[0].levelno == logging.ERROR
    assert unavailable[0].attributes["exit_callback_present"] is False  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_async_idle_watcher_applies_the_same_severity_split(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The asyncio watcher splits severity exactly like the threaded one."""
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )

    async def _fail(*_args: str) -> str:
        raise RuntimeError("tmux command failed (rc=1): no server running on /tmp/x/default")

    instance._tmux_output = _fail  # type: ignore[method-assign]
    exited = asyncio.Event()

    with caplog.at_level(logging.WARNING, logger=terminal_mod.__name__):
        instance.start_idle_watcher(lambda: None, on_exit=exited.set)
        await asyncio.wait_for(exited.wait(), timeout=5.0)

    unavailable = [r for r in caplog.records if "tmux unavailable after" in r.getMessage()]
    assert unavailable, "expected a 'tmux unavailable' log from the async watcher"
    assert unavailable[0].levelno == logging.WARNING
    assert unavailable[0].attributes["exit_callback_present"] is True  # type: ignore[attr-defined]


def test_threaded_idle_watcher_resets_transient_capture_failures(tmp_path: Path) -> None:
    """Successful pane captures reset the consecutive-failure threshold."""
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    captures = iter([None, None, "recovered once", None, None, "recovered twice"])
    exited = threading.Event()
    recovered_twice = threading.Event()
    successful_ticks = 0

    def _capture() -> tuple[bool, str] | None:
        snap = next(captures, "steady")
        return None if snap is None else (False, snap)

    def _on_tick() -> None:
        nonlocal successful_ticks
        successful_ticks += 1
        if successful_ticks >= 2:
            recovered_twice.set()

    instance._capture_pane_state_or_none = _capture  # type: ignore[method-assign]
    instance._tmux_session_exists_sync = lambda: False  # type: ignore[method-assign]

    instance.start_idle_watcher_thread(
        on_exit=exited.set,
        on_tick=_on_tick,
        poll_interval_s=0.01,
    )

    assert recovered_twice.wait(timeout=1.0)
    instance._stop_idle_watcher_thread()
    assert not exited.is_set()
    assert instance.running is True


def test_threaded_idle_watcher_uses_session_probe_to_confirm_capture_failure(
    tmp_path: Path,
) -> None:
    """A live has-session probe prevents a failed capture from becoming exit."""
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    exited = threading.Event()
    confirmed = threading.Event()
    confirmations = 0

    def _confirm() -> bool:
        nonlocal confirmations
        confirmations += 1
        if confirmations >= 4:
            confirmed.set()
        return True

    instance._capture_pane_state_or_none = lambda: None  # type: ignore[method-assign]
    instance._tmux_session_exists_sync = _confirm  # type: ignore[method-assign]

    instance.start_idle_watcher_thread(on_exit=exited.set, poll_interval_s=0.01)

    assert confirmed.wait(timeout=1.0)
    instance._stop_idle_watcher_thread()
    assert not exited.is_set()
    assert instance.running is True


def test_threaded_idle_watcher_treats_probe_start_failure_as_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Process exhaustion must not be misclassified as terminal exit."""
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    exited = threading.Event()
    retried = threading.Event()
    attempts = 0

    def _cannot_fork(*args: object, **kwargs: object) -> NoReturn:
        del args, kwargs
        nonlocal attempts
        attempts += 1
        if attempts >= 3:
            retried.set()
        raise BlockingIOError(errno.EAGAIN, "resource temporarily unavailable")

    monkeypatch.setattr(terminal_mod.subprocess, "run", _cannot_fork)
    monkeypatch.setattr(terminal_mod, "_TMUX_PROBE_START_FAILURE_BACKOFF_SECONDS", 0.01)

    instance.start_idle_watcher_thread(on_exit=exited.set, poll_interval_s=0.01)

    assert retried.wait(timeout=1.0)
    instance._stop_idle_watcher_thread()
    assert not exited.is_set()
    assert instance.running is True


class _RecordingStopEvent:
    """Stop event that never sleeps, records each requested wait, and stops after *ticks*."""

    def __init__(self, ticks: int) -> None:
        self.timeouts: list[float] = []
        self._ticks = ticks

    def wait(self, timeout: float | None = None) -> bool:
        self.timeouts.append(float(timeout or 0.0))
        return self.is_set()

    def is_set(self) -> bool:
        return len(self.timeouts) >= self._ticks


def test_threaded_idle_watcher_backs_off_and_throttles_logs_while_descriptors_are_exhausted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Sustained EMFILE at probe start backs off to the cap and warns once, not per retry."""
    instance = TerminalInstance(
        name="shell",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    stop_event = _RecordingStopEvent(ticks=40)
    attempt_marks: list[int] = []

    def _no_descriptors(*args: object, **kwargs: object) -> NoReturn:
        del args, kwargs
        attempt_marks.append(len(stop_event.timeouts))
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(terminal_mod.subprocess, "run", _no_descriptors)

    with caplog.at_level(logging.WARNING, logger=terminal_mod.__name__):
        instance._idle_watch_loop_threaded(
            stop_event,  # type: ignore[arg-type]
            poll_interval_s=1.0,
        )

    delays = [
        sum(stop_event.timeouts[start:end]) for start, end in itertools.pairwise(attempt_marks)
    ]
    warnings = [record for record in caplog.records if "could not start" in record.getMessage()]
    assert instance.running is True
    assert delays == [2.0, 3.0, 5.0, 9.0, *[17.0] * 15], f"retry delays: {delays}"
    assert len(warnings) == 1, (
        f"{len(warnings)} warnings for {len(attempt_marks)} failed probe starts"
    )


def test_threaded_idle_watcher_treats_confirmation_start_failure_as_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A confirmation probe that cannot start must not count toward exit."""
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    exited = threading.Event()
    retried = threading.Event()
    attempts = 0

    def _cannot_fork(*args: object, **kwargs: object) -> NoReturn:
        del args, kwargs
        nonlocal attempts
        attempts += 1
        if attempts >= 3:
            retried.set()
        raise BlockingIOError(errno.EAGAIN, "resource temporarily unavailable")

    instance._capture_pane_state_or_none = lambda: None  # type: ignore[method-assign]
    monkeypatch.setattr(terminal_mod.subprocess, "run", _cannot_fork)
    monkeypatch.setattr(terminal_mod, "_TMUX_PROBE_START_FAILURE_BACKOFF_SECONDS", 0.01)

    instance.start_idle_watcher_thread(on_exit=exited.set, poll_interval_s=0.01)

    assert retried.wait(timeout=1.0)
    instance._stop_idle_watcher_thread()
    assert not exited.is_set()
    assert instance.running is True


def test_threaded_idle_watcher_counts_permanent_probe_start_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A permanently missing tmux binary follows the normal exit threshold."""
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    exited = threading.Event()

    def _missing_tmux(*args: object, **kwargs: object) -> NoReturn:
        del args, kwargs
        raise FileNotFoundError(errno.ENOENT, "tmux not found")

    monkeypatch.setattr(terminal_mod.subprocess, "run", _missing_tmux)

    instance.start_idle_watcher_thread(on_exit=exited.set, poll_interval_s=0.01)

    assert exited.wait(timeout=1.0)
    assert instance.running is False


def test_threaded_idle_watcher_survives_probe_failures_without_death_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated inconclusive probes must not stop a live terminal."""
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    exited = threading.Event()
    probed_repeatedly = threading.Event()
    probes = 0

    def _connect_failure(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        nonlocal probes
        probes += 1
        # Each poll runs capture-pane + has-session; 8 calls exceed the
        # 3-consecutive-failure exit threshold.
        if probes >= 8:
            probed_repeatedly.set()
        return SimpleNamespace(
            returncode=1,
            stdout=b"",
            stderr=b"error connecting to /tmp/tmux.sock (Connection timed out)",
        )

    monkeypatch.setattr(terminal_mod.subprocess, "run", _connect_failure)
    monkeypatch.setattr(terminal_mod, "_TMUX_PROBE_START_FAILURE_BACKOFF_SECONDS", 0.01)

    instance.start_idle_watcher_thread(on_exit=exited.set, poll_interval_s=0.01)

    try:
        assert probed_repeatedly.wait(timeout=2.0)
    finally:
        instance._stop_idle_watcher_thread()
    assert not exited.is_set()
    assert instance.running is True


def test_threaded_idle_watcher_exits_when_tmux_confirms_no_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tmux's own "no server running" answer still confirms terminal death."""
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    exited = threading.Event()

    def _no_server(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            returncode=1,
            stdout=b"",
            stderr=b"no server running on /tmp/tmux.sock",
        )

    monkeypatch.setattr(terminal_mod.subprocess, "run", _no_server)

    instance.start_idle_watcher_thread(on_exit=exited.set, poll_interval_s=0.01)

    assert exited.wait(timeout=1.0)
    assert instance.running is False


@pytest.mark.asyncio
async def test_async_idle_watcher_treats_probe_start_failure_as_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The async capture path retries transient process-start failures."""
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    exited = asyncio.Event()
    retried = asyncio.Event()
    attempts = 0

    async def _cannot_fork(*args: object, **kwargs: object) -> NoReturn:
        del args, kwargs
        nonlocal attempts
        attempts += 1
        if attempts >= 2:
            retried.set()
        raise BlockingIOError(errno.EAGAIN, "resource temporarily unavailable")

    monkeypatch.setattr(terminal_mod.asyncio, "create_subprocess_exec", _cannot_fork)
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(terminal_mod, "_TMUX_PROBE_START_FAILURE_BACKOFF_SECONDS", 0.01)

    instance.start_idle_watcher(lambda: None, on_exit=exited.set)

    await asyncio.wait_for(retried.wait(), timeout=1.0)
    await instance._stop_idle_watcher()
    assert not exited.is_set()
    assert instance.running is True


@pytest.mark.asyncio
async def test_async_idle_watcher_treats_confirmation_start_failure_as_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The async has-session path retries transient process-start failures."""
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    exited = asyncio.Event()
    retried = asyncio.Event()
    confirmation_attempts = 0

    async def _create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
    ) -> _ProcessWithStdout:
        del stdout, stderr
        nonlocal confirmation_attempts
        if "capture-pane" in cmd:
            return _ProcessWithStdout(returncode=1)
        assert "has-session" in cmd
        confirmation_attempts += 1
        if confirmation_attempts >= 2:
            retried.set()
        raise BlockingIOError(errno.EAGAIN, "resource temporarily unavailable")

    monkeypatch.setattr(terminal_mod.asyncio, "create_subprocess_exec", _create_subprocess_exec)
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(terminal_mod, "_TMUX_PROBE_START_FAILURE_BACKOFF_SECONDS", 0.01)

    instance.start_idle_watcher(lambda: None, on_exit=exited.set)

    await asyncio.wait_for(retried.wait(), timeout=1.0)
    await instance._stop_idle_watcher()
    assert not exited.is_set()
    assert instance.running is True


@pytest.mark.asyncio
async def test_async_idle_watcher_backoff_resets_after_probes_start_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Start-failure delays double up to a cap and restart from the base after recovery.

    A cycle whose capture starts but whose pane-death probe cannot start still
    counts as a failure, so alternating starts cannot pin the delay at its base.
    """
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    no_descriptors = None
    outcomes: list[_ProcessWithStdout | None] = [
        *[no_descriptors] * 6,
        _ProcessWithStdout(stdout=b"$ "),
        no_descriptors,
        _ProcessWithStdout(stdout=b"$ "),
        _ProcessWithStdout(stdout=b"0 "),
        *[no_descriptors] * 2,
    ]

    async def _create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
    ) -> _ProcessWithStdout:
        del cmd, stdout, stderr
        outcome = outcomes.pop(0)
        if not outcomes:
            instance.running = False
        if outcome is None:
            raise OSError(errno.EMFILE, "Too many open files")
        return outcome

    delays: list[float] = []
    backoff = instance._probe_start_backoff_seconds

    def _recording_backoff() -> float:
        delays.append(backoff())
        return delays[-1]

    instance._probe_start_backoff_seconds = _recording_backoff  # type: ignore[method-assign]
    monkeypatch.setattr(terminal_mod.asyncio, "create_subprocess_exec", _create_subprocess_exec)
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_INTERVAL_SECONDS", 0.001)
    monkeypatch.setattr(terminal_mod, "_TMUX_PROBE_START_FAILURE_BACKOFF_SECONDS", 0.001)

    with caplog.at_level(logging.DEBUG, logger=terminal_mod.__name__):
        await asyncio.wait_for(instance._idle_watch_loop(lambda: None), timeout=1.0)

    assert delays == [0.001, 0.002, 0.004, 0.008, 0.016, 0.016, 0.016, 0.001, 0.002]
    start_failures = [r for r in caplog.records if "could not start" in r.getMessage()]
    assert [r.levelno for r in start_failures] == [logging.WARNING] + [logging.DEBUG] * 8
    recoveries = [r for r in caplog.records if "started again" in r.getMessage()]
    assert [(r.levelno, r.getMessage()) for r in recoveries] == [
        (logging.INFO, "tmux probes for terminal runtime:main started again after 7 failures")
    ]


def test_probe_start_warning_repeats_once_the_log_interval_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Start failures warn again once the throttle window has elapsed."""
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    clock = iter([1000.0, 1059.9, 1060.0, 1061.0])
    monkeypatch.setattr(terminal_mod, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    exhausted = OSError(errno.EMFILE, "Too many open files")

    with caplog.at_level(logging.DEBUG, logger=terminal_mod.__name__):
        for _ in range(4):
            instance._log_probe_start_failure("capture-pane", exhausted)

    start_failures = [r for r in caplog.records if "could not start" in r.getMessage()]
    assert [r.levelno for r in start_failures] == [
        logging.WARNING,
        logging.DEBUG,
        logging.WARNING,
        logging.DEBUG,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("threaded", [False, True], ids=["async", "threaded"])
@pytest.mark.parametrize(
    ("session_probe_fails", "expected_delays"),
    [(False, [0.001, 0.002, 0.004, 0.001]), (True, [0.001, 0.002, 0.004, 0.001, 0.001])],
    ids=["session-exists", "session-unknown"],
)
async def test_idle_watcher_backoff_resets_when_has_session_runs_after_a_failed_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    threaded: bool,
    session_probe_fails: bool,
    expected_delays: list[float],
) -> None:
    """A has-session that starts ends a start-failure streak, even when it fails inconclusively."""
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    no_descriptors = None
    outcomes: list[_ProcessWithStdout | None] = [
        *[no_descriptors] * 3,
        _ProcessWithStdout(returncode=1, stderr=b"server busy"),
        _ProcessWithStdout(returncode=1, stderr=b"server busy")
        if session_probe_fails
        else _ProcessWithStdout(),
        no_descriptors,
    ]

    def _next_probe(*_args: object, **_kwargs: object) -> _ProcessWithStdout:
        outcome = outcomes.pop(0)
        if not outcomes:
            instance.running = False
        if outcome is None:
            raise OSError(errno.EMFILE, "Too many open files")
        return outcome

    async def _create_subprocess_exec(*args: object, **kwargs: object) -> _ProcessWithStdout:
        return _next_probe(*args, **kwargs)

    delays: list[float] = []
    backoff = instance._probe_start_backoff_seconds

    def _recording_backoff() -> float:
        delays.append(backoff())
        return delays[-1]

    instance._probe_start_backoff_seconds = _recording_backoff  # type: ignore[method-assign]
    monkeypatch.setattr(terminal_mod.subprocess, "run", _next_probe)
    monkeypatch.setattr(terminal_mod.asyncio, "create_subprocess_exec", _create_subprocess_exec)
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_INTERVAL_SECONDS", 0.001)
    monkeypatch.setattr(terminal_mod, "_TMUX_PROBE_START_FAILURE_BACKOFF_SECONDS", 0.001)

    with caplog.at_level(logging.DEBUG, logger=terminal_mod.__name__):
        if threaded:
            instance._idle_watch_loop_threaded(
                _RecordingStopEvent(ticks=100),  # type: ignore[arg-type]
                poll_interval_s=0.001,
            )
        else:
            await asyncio.wait_for(instance._idle_watch_loop(lambda: None), timeout=1.0)

    assert delays == expected_delays
    recoveries = [r.getMessage() for r in caplog.records if "started again" in r.getMessage()]
    assert recoveries == ["tmux probes for terminal runtime:main started again after 3 failures"]


@pytest.mark.asyncio
async def test_close_kills_tmux_when_socket_exists_after_running_cleared(tmp_path: Path) -> None:
    """Cleanup kills a surviving tmux server even after a watcher marked it dead."""
    private_dir = tmp_path / "terminal"
    private_dir.mkdir()
    socket_path = private_dir / "tmux.sock"
    socket_path.touch()
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=socket_path,
        private_dir=private_dir,
        running=False,
    )
    commands: list[tuple[str, ...]] = []

    async def _tmux(*args: str) -> None:
        commands.append(args)

    instance._tmux = _tmux  # type: ignore[method-assign]

    await instance.close()

    assert commands == [("kill-server",)]
    assert not private_dir.exists()


def test_capture_probe_logs_command_return_code_and_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Watcher probe errors retain the evidence needed to diagnose tmux failures."""
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / 'tmux "quoted"\npath.sock',
        private_dir=tmp_path,
        running=True,
    )

    monkeypatch.setattr(
        terminal_mod.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=17,
            stdout=b"",
            stderr=b'fork failed: "resource unavailable"\ninvalid byte: \xff',
        ),
    )

    with caplog.at_level(logging.WARNING, logger=terminal_mod.__name__):
        state = instance._capture_pane_state_or_none()

    assert state is None
    message = caplog.records[-1].getMessage()
    assert "rc=17" in message
    assert "\n" not in message
    payload = json.loads(message.split("(rc=17): ", 1)[1])
    assert payload == {
        "cmd": [
            terminal_mod._tmux_executable(),
            "-S",
            str(instance.socket_path),
            "-f",
            terminal_mod._TMUX_CONFIG_PATH,
            "list-panes",
            "-t",
            "main",
            "-F",
            "#{pane_dead} #{pane_dead_status}",
            ";",
            "capture-pane",
            "-t",
            "main",
            "-p",
            "-e",
        ],
        "detail": 'fork failed: "resource unavailable"\ninvalid byte: \ufffd',
    }
    record = next(record for record in caplog.records if record.name == terminal_mod.__name__)
    assert record.event_name == "terminal_probe_failed"
    assert record.attributes["terminal_instance_id"] == instance.diagnostic_id


def test_threaded_idle_watcher_fires_on_tick_each_poll(tmp_path: Path) -> None:
    """``on_tick`` fires every poll (not only on pane change), so the
    claude-native status-file poller runs on the watcher cadence.

    :param tmp_path: Temporary directory used for placeholder tmux paths.
    """
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    # A steady, unchanging pane: no activity edges, but ticks still fire.
    instance._capture_pane_state_or_none = lambda: (False, "steady frame")  # type: ignore[method-assign]
    ticks = threading.Event()
    count = {"n": 0}

    def _on_tick() -> None:
        count["n"] += 1
        if count["n"] >= 3:
            ticks.set()

    instance.start_idle_watcher_thread(on_tick=_on_tick, poll_interval_s=0.01)
    assert ticks.wait(timeout=1.0)
    instance._stop_idle_watcher_thread()
    assert count["n"] >= 3


def test_threaded_idle_watcher_records_when_output_changed_the_screen(tmp_path: Path) -> None:
    """``screen_changed_within`` reports the watcher's screen diff, or ``None``
    when the watcher has not watched for the whole window or has gone stale.

    :param tmp_path: Temporary directory used for placeholder tmux paths.
    """
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    frames = iter(["booting", "working 1", "working 2"])
    current = {"frame": "booting"}

    def _capture() -> tuple[bool, str]:
        current["frame"] = next(frames, current["frame"])
        return False, current["frame"]

    instance._capture_pane_state_or_none = _capture  # type: ignore[method-assign]
    ticks = threading.Event()
    count = {"n": 0}

    def _on_tick() -> None:
        count["n"] += 1
        if count["n"] >= 5:
            ticks.set()

    assert instance.screen_changed_within(60.0) is None
    instance.start_idle_watcher_thread(on_tick=_on_tick, poll_interval_s=0.01)
    assert ticks.wait(timeout=1.0)
    try:
        assert instance.screen_changed_within(60.0) is None, "watched for less than the window"
        assert instance._screen_watch_started_at is not None
        instance._screen_watch_started_at -= 120.0
        assert instance.screen_changed_within(60.0) is True
        assert instance._screen_changed_at is not None
        instance._screen_changed_at -= 120.0
        assert instance.screen_changed_within(60.0) is False
    finally:
        instance._stop_idle_watcher_thread()
    assert instance._screen_watched_at is not None
    instance._screen_watched_at -= 60.0
    assert instance.screen_changed_within(60.0) is None, "a stale capture says nothing"


def test_pane_pid_sync_returns_pane_process_pid(tmp_path: Path) -> None:
    """``pane_pid_sync`` parses the tmux ``#{pane_pid}`` value.

    :param tmp_path: Temporary directory used for placeholder tmux paths.
    """
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    instance._tmux_output_sync = lambda *args: "54321\n"  # type: ignore[method-assign]
    assert instance.pane_pid_sync() == 54321

    # A tmux failure (server gone) yields ``None`` rather than raising.
    def _raise(*args: object) -> str:
        raise RuntimeError("no server")

    instance._tmux_output_sync = _raise  # type: ignore[method-assign]
    assert instance.pane_pid_sync() is None


@dataclass
class _ProcessWithStdout:
    stdout: bytes = b""
    returncode: int = 0
    stderr: bytes = b""

    async def communicate(self) -> tuple[bytes, bytes]:
        return self.stdout, self.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["_tmux", "_tmux_output"])
async def test_cancelled_tmux_command_reaps_its_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """Cancelling terminal I/O must not leave a blocked tmux client behind."""
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )
    spawned: asyncio.Future[asyncio.subprocess.Process] = (
        asyncio.get_running_loop().create_future()
    )
    create_subprocess = asyncio.create_subprocess_exec

    async def spawn(*args: str, **kwargs: object) -> asyncio.subprocess.Process:
        process = await create_subprocess(
            sys.executable,
            "-c",
            "import time; time.sleep(60)",
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
        )
        spawned.set_result(process)
        return process

    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(create_subprocess_exec=spawn, subprocess=asyncio.subprocess),
    )
    task = asyncio.create_task(getattr(instance, method)("wait-for", "blocked"))
    process = await asyncio.wait_for(asyncio.shield(spawned), timeout=5)
    try:
        assert process.returncode is None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert process.returncode is not None
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


@pytest.mark.parametrize(
    "error_number",
    [errno.EAGAIN, errno.EWOULDBLOCK, errno.ENOMEM, errno.EMFILE, errno.ENFILE],
)
def test_tmux_process_start_error_classifies_resource_pressure_as_transient(
    error_number: int,
) -> None:
    """Only retryable host resource failures produce UNKNOWN liveness."""
    error = terminal_mod._tmux_process_start_error(
        ["tmux", "has-session"], OSError(error_number, "resource pressure")
    )

    assert isinstance(error, terminal_mod._TmuxProcessStartError)


@pytest.mark.parametrize("error_number", [errno.ENOENT, errno.EACCES])
def test_tmux_process_start_error_keeps_permanent_failure_non_transient(
    error_number: int,
) -> None:
    """Missing or inaccessible tmux follows the normal failure path."""
    error = terminal_mod._tmux_process_start_error(
        ["tmux", "has-session"], OSError(error_number, "permanent failure")
    )

    assert isinstance(error, RuntimeError)
    assert not isinstance(error, terminal_mod._TmuxProcessStartError)


@pytest.fixture(
    params=[
        (b"no server running on /tmp/tmux.sock", False),
        (b"can't find session: main", False),
        (b"can't find window: main", False),
        (b"can't find pane: main", False),
        (b"no current target", False),
        (b"server exited", False),
        (b"server exited unexpectedly", False),
        (b"lost server", False),
        (b"session not found", False),
        (b"no such session", False),
        (b"error connecting to /tmp/tmux.sock (No such file or directory)", False),
        (b"error connecting to /tmp/tmux.sock (Connection timed out)", None),
        (b"error connecting to socket (transient failure)", None),
        (b"error connecting to /tmp/no such session (Permission denied)", None),
        (b"", None),
    ]
)
def tmux_probe_result(request: pytest.FixtureRequest) -> tuple[bytes, bool | None]:
    return request.param


def test_session_exists_sync_confirms_death_only_on_tmux_gone_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmux_probe_result: tuple[bytes, bool | None],
) -> None:
    stderr, expected = tmux_probe_result
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    monkeypatch.setattr(
        terminal_mod.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=b"", stderr=stderr),
    )

    assert instance._tmux_session_exists_sync() is expected
    assert instance._probe_failures[-1]["returncode"] == 1
    assert instance._probe_failures[-1]["error"] == (stderr.decode() or "<no stderr>")


@pytest.mark.asyncio
async def test_session_exists_async_confirms_death_only_on_tmux_gone_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmux_probe_result: tuple[bytes, bool | None],
) -> None:
    stderr, expected = tmux_probe_result
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    probe = AsyncMock(return_value=_ProcessWithStdout(returncode=1, stderr=stderr))
    monkeypatch.setattr(terminal_mod.asyncio, "create_subprocess_exec", probe)

    assert await instance._tmux_session_exists_async() is expected
    assert instance._probe_failures[-1]["returncode"] == 1
    assert instance._probe_failures[-1]["error"] == (stderr.decode() or "<no stderr>")


def test_threaded_idle_watcher_reports_exit_on_dead_pane(tmp_path: Path) -> None:
    """
    A dead pane (process exited, server kept by remain-on-exit) fires on_exit.

    Issue #540: with ``remain-on-exit on`` the inner CLI's exit no longer takes
    down the server, so ``capture-pane`` keeps succeeding. The watcher must
    still report the exit by noticing the dead pane — otherwise the session
    hangs, mistaking the frozen final frame for an idle agent. The last pane
    text must survive so the exit can be diagnosed.

    :param tmp_path: Temporary directory for the placeholder tmux socket.
    """
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    exited = threading.Event()
    # capture-pane still succeeds (server alive); the pane is dead.
    instance._capture_pane_state_or_none = lambda: (  # type: ignore[method-assign]
        True,
        "claude exited: boom\nbye",
    )

    instance.start_idle_watcher_thread(on_exit=exited.set, poll_interval_s=0.01)

    assert exited.wait(timeout=1.0)
    assert instance.running is False
    assert instance.last_pane_text() == "claude exited: boom\nbye"


def test_threaded_idle_watcher_retries_unknown_pane_death(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pane probe that cannot start backs off without reporting exit."""
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    exited = threading.Event()
    retried = threading.Event()
    attempts = 0

    def _cannot_probe(*args: str) -> NoReturn:
        del args
        nonlocal attempts
        attempts += 1
        if attempts >= 2:
            retried.set()
        raise terminal_mod._TmuxProcessStartError("resource temporarily unavailable")

    instance._tmux_output_sync = _cannot_probe  # type: ignore[method-assign]
    monkeypatch.setattr(terminal_mod, "_TMUX_PROBE_START_FAILURE_BACKOFF_SECONDS", 0.01)

    instance.start_idle_watcher_thread(on_exit=exited.set, poll_interval_s=0.01)

    assert retried.wait(timeout=3.0)
    instance._stop_idle_watcher_thread()
    assert not exited.is_set()
    assert instance.running is True


def test_threaded_idle_watcher_warns_once_while_probes_cannot_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Repeated probe start failures at the descriptor limit do not log one warning each."""
    instance = _idle_watch_instance(tmp_path)
    retried = threading.Event()
    attempts = 0

    def _cannot_probe(*args: str) -> NoReturn:
        del args
        nonlocal attempts
        attempts += 1
        if attempts >= 3:
            retried.set()
        raise terminal_mod._TmuxProcessStartError(
            "tmux command could not start: [Errno 24] Too many open files"
        )

    instance._tmux_output_sync = _cannot_probe  # type: ignore[method-assign]
    monkeypatch.setattr(terminal_mod, "_TMUX_PROBE_START_FAILURE_BACKOFF_SECONDS", 0.01)
    caplog.set_level(logging.WARNING, logger=terminal_mod.__name__)

    instance.start_idle_watcher_thread(on_exit=lambda: None, poll_interval_s=0.01)
    try:
        assert retried.wait(timeout=15.0)
    finally:
        instance._stop_idle_watcher_thread()

    warnings = [
        record
        for record in caplog.records
        if record.name == terminal_mod.__name__ and record.levelno >= logging.WARNING
    ]
    assert len(warnings) == 1, f"{len(warnings)} warnings for {attempts} failed probe starts"


def _idle_watch_instance(tmp_path: Path) -> TerminalInstance:
    """Build a running terminal instance for idle-watcher unit tests."""
    return TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )


class _StubDetector:
    """Minimal :class:`_IdleDetector` stand-in for interval-policy tests."""

    def __init__(self, *, changed: bool, quiescent: bool) -> None:
        self.changed_this_tick = changed
        self._quiescent = quiescent

    def quiescent_for(self, seconds: float) -> bool:
        del seconds
        return self._quiescent


def test_next_idle_poll_interval_grows_toward_capped_ceiling() -> None:
    """Backoff grows geometrically but never past the per-base ceiling."""
    # Generic 1s base: the global 2s cap bounds growth.
    assert terminal_mod._next_idle_poll_interval(1.0, 1.0) == 2.0
    assert terminal_mod._next_idle_poll_interval(2.0, 1.0) == 2.0
    # Fast 0.2s claude-native base: base * max-multiple (2s) bounds growth.
    assert terminal_mod._next_idle_poll_interval(0.2, 0.2) == pytest.approx(0.4)
    assert terminal_mod._next_idle_poll_interval(1.6, 0.2) == pytest.approx(2.0)
    assert terminal_mod._next_idle_poll_interval(2.0, 0.2) == pytest.approx(2.0)


def test_idle_poll_backoff_env_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    """The env var pins the base cadence without a code rollback."""
    monkeypatch.delenv(terminal_mod._IDLE_POLL_BACKOFF_ENV_VAR, raising=False)
    assert terminal_mod._idle_poll_backoff_enabled() is True
    for off in ("0", "false", "no", "off", "OFF", " Off "):
        monkeypatch.setenv(terminal_mod._IDLE_POLL_BACKOFF_ENV_VAR, off)
        assert terminal_mod._idle_poll_backoff_enabled() is False
    monkeypatch.setenv(terminal_mod._IDLE_POLL_BACKOFF_ENV_VAR, "1")
    assert terminal_mod._idle_poll_backoff_enabled() is True


def test_wake_signal_coalesces_and_latches_expected_output() -> None:
    """Repeated wakes collapse to one; expect_output latches until consumed."""
    signal = terminal_mod._WakeSignal()
    assert signal.consume(0.0) == (False, False)
    signal.wake(expect_output=False)
    signal.wake(expect_output=True)
    signal.wake(expect_output=False)
    assert signal.consume(0.0) == (True, True)
    assert signal.consume(0.0) == (False, False)


def test_wake_signal_consume_returns_on_wake_not_timeout() -> None:
    """A backed-off watcher's wait returns on the wake, not the full timeout."""
    signal = terminal_mod._WakeSignal()

    def _producer() -> None:
        time.sleep(0.05)
        signal.wake(expect_output=True)

    threading.Thread(target=_producer, daemon=True).start()
    start = time.monotonic()
    woken, expects_output = signal.consume(5.0)
    elapsed = time.monotonic() - start
    assert woken is True and expects_output is True
    assert elapsed < 1.0


def test_idle_detector_quiescent_for_tracks_last_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``quiescent_for`` accrues quiet time, and a content change resets it."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(terminal_mod.time, "monotonic", lambda: clock["now"])
    detector = terminal_mod._IdleDetector()
    detector.tick("frame-one")
    clock["now"] = 1005.0
    assert detector.quiescent_for(5.0) is True
    assert detector.quiescent_for(6.0) is False
    # A changed snapshot resets the quiet clock.
    detector.tick("frame-two")
    assert detector.quiescent_for(5.0) is False
    # An unchanged snapshot keeps accruing from the last change.
    clock["now"] = 1011.0
    detector.tick("frame-two")
    assert detector.quiescent_for(5.0) is True


def test_next_watch_interval_backs_off_only_when_fully_quiet(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Interval growth is held back by any signal that the pane is not idle."""
    instance = _idle_watch_instance(tmp_path)
    quiet = _StubDetector(changed=False, quiescent=True)

    def interval(**kwargs: object) -> float:
        base = {
            "detector": quiet,
            "woken": False,
            "backoff_enabled": True,
            "backoff_allowed": None,
            "hold_base_until": 0.0,
            "now": 100.0,
        }
        base.update(kwargs)
        return instance._next_watch_interval(1.0, 1.0, **base)  # type: ignore[arg-type]

    # Fully quiet and allowed → grows one step, capped at the global 2s.
    assert interval() == 2.0
    assert interval(backoff_allowed=lambda: True) == 2.0
    # Any "not idle" signal pins the base cadence.
    assert interval(detector=_StubDetector(changed=True, quiescent=True)) == 1.0
    assert interval(detector=_StubDetector(changed=False, quiescent=False)) == 1.0
    assert interval(woken=True) == 1.0
    assert interval(backoff_enabled=False) == 1.0
    assert interval(backoff_allowed=lambda: False) == 1.0
    assert interval(hold_base_until=200.0) == 1.0

    # A failing predicate holds the base cadence instead of ending the watcher,
    # and is logged once rather than on every tick.
    def failing_predicate() -> bool:
        raise NameError("status poller gone")

    with caplog.at_level(logging.ERROR, logger="omnigent.inner.terminal"):
        assert interval(backoff_allowed=failing_predicate) == 1.0
        assert interval(backoff_allowed=failing_predicate) == 1.0
    failures = [r for r in caplog.records if "backoff predicate failed" in r.getMessage()]
    assert len(failures) == 1


def test_tmux_executable_for_path_caches_and_searches_path_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolution is cached per ``PATH`` value and searches that value.

    An unchanged ``PATH`` reuses the cached binary without re-walking it; a
    changed ``PATH`` re-resolves. Each lookup searches the same ``PATH`` string
    used as the cache key, so a cached result matches the path it was found on.
    """
    terminal_mod._tmux_executable_for_path.cache_clear()
    searched: list[str | None] = []

    def _fake_which(cmd: str, path: str | None = None) -> str | None:
        searched.append(path)
        return f"{path}/tmux"

    monkeypatch.setattr(terminal_mod.shutil, "which", _fake_which)
    try:
        first = terminal_mod._tmux_executable_for_path("/a/bin")
        cached = terminal_mod._tmux_executable_for_path("/a/bin")
        changed = terminal_mod._tmux_executable_for_path("/b/bin")
    finally:
        terminal_mod._tmux_executable_for_path.cache_clear()

    assert first == "/a/bin/tmux"
    assert cached == "/a/bin/tmux"
    assert changed == "/b/bin/tmux"
    # One walk per distinct PATH, each searching exactly its own value.
    assert searched == ["/a/bin", "/b/bin"]


def test_capture_pane_state_or_none_folds_liveness_and_capture(tmp_path: Path) -> None:
    """One tmux invocation yields both the dead/alive flag and the capture."""
    instance = _idle_watch_instance(tmp_path)
    calls: list[tuple[str, ...]] = []

    def _one_shot(*args: str) -> str:
        calls.append(args)
        return "0 \n\x1b[31mframe line\x1b[0m\nsecond"

    instance._tmux_output_sync = _one_shot  # type: ignore[method-assign]
    assert instance._capture_pane_state_or_none() == (False, "\x1b[31mframe line\x1b[0m\nsecond")
    assert len(calls) == 1
    assert calls[0][0] == "list-panes"
    assert ";" in calls[0] and "capture-pane" in calls[0]
    assert instance.last_exit_status() is None

    instance._tmux_output_sync = lambda *a: "1 42\nfinal frame"  # type: ignore[method-assign]
    assert instance._capture_pane_state_or_none() == (True, "final frame")
    assert instance.last_exit_status() == 42


def test_threaded_watcher_reduces_tmux_forks_once_pane_is_quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An idle pane bounds the watcher's tmux forks near the backed-off ceiling."""
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_BACKOFF_AFTER_SECONDS", 0.03)
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_BACKOFF_MAX_MULTIPLE", 1000.0)
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_MAX_INTERVAL_SECONDS", 0.2)

    def forks_over_window(*, backoff: bool) -> int:
        monkeypatch.setenv(terminal_mod._IDLE_POLL_BACKOFF_ENV_VAR, "1" if backoff else "0")
        instance = _idle_watch_instance(tmp_path)
        count = {"n": 0}

        def _capture() -> tuple[bool, str]:
            count["n"] += 1
            return (False, "steady")

        instance._capture_pane_state_or_none = _capture  # type: ignore[method-assign]
        instance.start_idle_watcher_thread(on_tick=lambda: None, poll_interval_s=0.01)
        time.sleep(1.0)
        instance._stop_idle_watcher_thread()
        return count["n"]

    without_backoff = forks_over_window(backoff=False)
    with_backoff = forks_over_window(backoff=True)
    # Backoff must strictly cut forks and bound them near the ceiling rate
    # (window / max interval plus the geometric ramp), not the base-tick rate.
    assert with_backoff < without_backoff
    assert with_backoff <= 15


def test_threaded_watcher_wakes_promptly_from_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wake interrupts a backed-off watcher's multi-second sleep at once."""
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_BACKOFF_AFTER_SECONDS", 0.02)
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_BACKOFF_MAX_MULTIPLE", 1000.0)
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_MAX_INTERVAL_SECONDS", 2.0)
    instance = _idle_watch_instance(tmp_path)
    ticks = {"n": 0}

    def _capture() -> tuple[bool, str]:
        ticks["n"] += 1
        return (False, "steady")

    instance._capture_pane_state_or_none = _capture  # type: ignore[method-assign]
    instance.start_idle_watcher_thread(on_tick=lambda: None, poll_interval_s=0.01)
    try:
        # Grow the interval to the 2s ceiling, then align to the start of a
        # fresh backed-off sleep so the wake has the full ceiling to beat.
        time.sleep(1.5)
        start = ticks["n"]
        align_deadline = time.monotonic() + 10.0
        while ticks["n"] == start:
            assert time.monotonic() < align_deadline, "watcher stopped ticking"
            time.sleep(0.01)
        before = ticks["n"]
        woke_at = time.monotonic()
        instance.wake_idle_watcher()
        deadline = woke_at + 1.0
        while ticks["n"] == before and time.monotonic() < deadline:
            time.sleep(0.005)
        latency = time.monotonic() - woke_at
    finally:
        instance._stop_idle_watcher_thread()
    assert ticks["n"] > before
    assert latency < 1.0  # far below the ~2s sleep the wake interrupted


def test_threaded_idle_watcher_confirms_exit_at_base_cadence_after_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backed-off watcher drops to the base cadence to confirm an exit."""
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_BACKOFF_AFTER_SECONDS", 0.03)
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_BACKOFF_MAX_MULTIPLE", 1000.0)
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_MAX_INTERVAL_SECONDS", 0.5)
    monkeypatch.setenv(terminal_mod._IDLE_POLL_BACKOFF_ENV_VAR, "1")
    now = 1000.0
    monkeypatch.setattr(terminal_mod, "time", SimpleNamespace(monotonic=lambda: now))
    stop = threading.Event()

    def wait(timeout: float) -> bool:
        nonlocal now
        now += timeout
        return False

    # Measure the requested cadence, independent of OS thread scheduling.
    monkeypatch.setattr(stop, "wait", wait)
    instance = _idle_watch_instance(tmp_path)
    instance._tmux_session_exists_sync = lambda: False  # type: ignore[method-assign]
    quiet_capture_times: list[float] = []
    failed_capture_times: list[float] = []

    def _capture() -> tuple[bool, str] | None:
        assert len(quiet_capture_times) + len(failed_capture_times) < 20
        if failed_capture_times or (
            len(quiet_capture_times) >= 2
            and quiet_capture_times[-1] - quiet_capture_times[-2] >= 0.4
        ):
            failed_capture_times.append(now)
            return None
        quiet_capture_times.append(now)
        return (False, "steady")

    instance._capture_pane_state_or_none = _capture  # type: ignore[method-assign]
    exited = threading.Event()
    instance._idle_watch_loop_threaded(stop, on_exit=exited.set, poll_interval_s=0.01)

    assert quiet_capture_times[-1] - quiet_capture_times[-2] == pytest.approx(0.5)
    assert len(quiet_capture_times) <= 15
    assert len(failed_capture_times) == 3
    assert failed_capture_times[1] - failed_capture_times[0] == pytest.approx(0.01)
    assert failed_capture_times[2] - failed_capture_times[1] == pytest.approx(0.01)
    assert exited.is_set()
    assert instance.running is False


@pytest.mark.asyncio
async def test_async_idle_watcher_retries_unknown_pane_death(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The async watcher also backs off when pane-death liveness is unknown."""
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    exited = asyncio.Event()
    retried = asyncio.Event()
    attempts = 0

    async def _tmux_output(*args: str) -> str:
        nonlocal attempts
        if args[0] == "capture-pane":
            return "steady frame"
        attempts += 1
        if attempts >= 2:
            retried.set()
        raise terminal_mod._TmuxProcessStartError("resource temporarily unavailable")

    instance._tmux_output = _tmux_output  # type: ignore[method-assign]
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(terminal_mod, "_TMUX_PROBE_START_FAILURE_BACKOFF_SECONDS", 0.01)

    instance.start_idle_watcher(lambda: None, on_exit=exited.set)

    await asyncio.wait_for(retried.wait(), timeout=1.0)
    await instance._stop_idle_watcher()
    assert not exited.is_set()
    assert instance.running is True


@pytest.mark.asyncio
async def test_is_alive_false_when_pane_dead(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``is_alive`` reports False for a dead pane even though the session exists.

    With ``remain-on-exit on`` the session outlives the inner process, so a
    plain ``has-session`` would wrongly report the agent as alive. ``is_alive``
    must probe ``#{pane_dead}`` and treat a dead pane as not-alive so the
    existing death-driven teardown still fires.

    :param tmp_path: Temporary directory for the placeholder tmux socket.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    captured: list[list[str]] = []

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
    ) -> _ProcessWithStdout:
        """Capture argv and report a dead pane (``#{pane_dead}`` -> ``1``)."""
        del stdout, stderr
        captured.append(list(cmd))
        output = b"1 2\n" if "list-panes" in cmd else b"error: invalid startup argument\n"
        return _ProcessWithStdout(stdout=output, returncode=0)

    monkeypatch.setattr(
        terminal_mod.asyncio, "create_subprocess_exec", fake_create_subprocess_exec
    )

    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )

    assert await instance.is_alive() is False
    assert instance.running is False
    # Must probe the pane-dead flag, not merely whether the session exists.
    assert captured, "is_alive never forked a tmux probe"
    assert captured[0][-1] == "#{pane_dead} #{pane_dead_status}"
    assert instance.last_exit_status() == 2
    assert instance.last_pane_text() == "error: invalid startup argument"


@pytest.mark.parametrize("detection", ["is_alive", "async_watcher", "threaded_watcher"])
@pytest.mark.parametrize(
    ("final_fields", "expected_status", "expected_signal"),
    [
        ("1|2|", 2, None),
        ("1|0|", 0, None),
        ("1||TERM", None, "SIGTERM"),
        ("1||15", None, "SIGTERM"),
        ("1||RTMIN+1", None, "RTMIN+1"),
        ("1||999", None, "999"),
        ("1||", None, None),
        ("malformed", None, None),
        (None, None, None),
    ],
)
async def test_dead_pane_refreshes_pending_wait_status_before_reporting_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    detection: str,
    final_fields: str | None,
    expected_status: int | None,
    expected_signal: str | None,
) -> None:
    """PTY EOF may arrive before tmux has reaped the child and stored its status."""
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
        keep_alive_after_exit=True,
    )
    refresh_calls = 0
    reap_requests = 0

    def output(*args: str) -> str:
        nonlocal refresh_calls, reap_requests
        if args[0] == "run-shell":
            assert args == ("run-shell", "-b", ":")
            reap_requests += 1
            return ""
        if args[0] == "list-panes":
            if args[-1] != terminal_mod._PANE_EXIT_STATUS_FORMAT:
                return "1\n"
            refresh_calls += 1
            if refresh_calls == 1:
                return "1||\n"
            if final_fields is None:
                raise RuntimeError("tmux target gone")
            return final_fields
        if args[0] == "display-message":
            return "0 10000\nsafe exit diagnostic\n"
        if args[0] == "capture-pane":
            return "visible final frame\n"
        assert args[0] == "detach-client"
        return ""

    monkeypatch.setattr(instance, "_tmux_output", AsyncMock(side_effect=output))
    monkeypatch.setattr(instance, "_tmux_output_sync", output)
    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(
            **{
                **vars(asyncio),
                "create_subprocess_exec": AsyncMock(
                    return_value=_ProcessWithStdout(stdout=b"1\n", returncode=0)
                ),
            }
        ),
    )
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_INTERVAL_SECONDS", 0.001)
    monkeypatch.setattr(terminal_mod, "_EXIT_STATUS_POLL_SECONDS", 0.001)
    # An expired budget must still report an unknown-status exit immediately.
    monkeypatch.setattr(
        terminal_mod, "_EXIT_STATUS_REFRESH_SECONDS", 0 if final_fields == "1||" else 5
    )
    try:
        if detection == "threaded_watcher":
            exited = threading.Event()
            instance.start_idle_watcher_thread(on_exit=exited.set, poll_interval_s=0.001)
            assert await asyncio.to_thread(exited.wait, 1)
        elif detection == "async_watcher":
            exited_async = asyncio.Event()
            instance.start_idle_watcher(lambda: None, on_exit=exited_async.set)
            await asyncio.wait_for(exited_async.wait(), timeout=1)
        else:
            assert await asyncio.wait_for(instance.is_alive(), timeout=1) is False

        assert instance.running is False
        assert instance.last_exit_status() == expected_status
        assert instance.last_exit_signal() == expected_signal
        assert instance.last_exit_text() == "safe exit diagnostic"
        assert refresh_calls == (1 if final_fields == "1||" else 2)
        assert reap_requests == (0 if final_fields == "1||" else 1)
    finally:
        await instance._stop_idle_watcher()
        instance._stop_idle_watcher_thread()


@pytest.mark.parametrize("capture", ["async", "sync"])
async def test_exit_status_refresh_recovers_a_lost_child_notification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capture: str
) -> None:
    """A missed SIGCHLD leaves the pane unreaped until another server child exits."""
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )
    clock = iter([10.0, 10.04, 10.09, 10.1])
    monkeypatch.setattr(
        terminal_mod, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _: None)
    )
    monkeypatch.setattr(terminal_mod, "_EXIT_STATUS_POLL_SECONDS", 0)
    probes = 0
    reap_requests = 0

    def output(*args: str) -> str:
        nonlocal probes, reap_requests
        if args[0] == "run-shell":
            assert args == ("run-shell", "-b", ":")
            reap_requests += 1
            return ""
        assert args[0] == "list-panes"
        probes += 1
        return "1|2|" if reap_requests and probes >= 3 else "1||"

    monkeypatch.setattr(instance, "_tmux_output", AsyncMock(side_effect=output))
    monkeypatch.setattr(instance, "_tmux_output_sync", output)
    if capture == "async":
        await instance._refresh_exit_status()
    else:
        instance._refresh_exit_status_sync()

    assert instance.last_exit_status() == 2
    assert probes == 3
    assert reap_requests == 1


@pytest.mark.parametrize("capture", ["async", "sync"])
@pytest.mark.parametrize("fields", ["1|0|", "1|2|", "1||TERM", "1||15"])
async def test_exit_status_refresh_does_not_nudge_already_reaped_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capture: str, fields: str
) -> None:
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )
    commands: list[tuple[str, ...]] = []

    def output(*args: str) -> str:
        commands.append(args)
        return fields

    monkeypatch.setattr(instance, "_tmux_output", AsyncMock(side_effect=output))
    monkeypatch.setattr(instance, "_tmux_output_sync", output)
    if capture == "async":
        await instance._refresh_exit_status()
    else:
        instance._refresh_exit_status_sync()

    assert len(commands) == 1
    assert commands[0][0] == "list-panes"


@pytest.mark.parametrize("cancel_during", ["probe", "reap_request"])
async def test_exit_status_refresh_propagates_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_during: str
) -> None:
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )
    probing = asyncio.Event()

    async def waiting_probe(*args: str) -> str:
        if cancel_during == "reap_request" and args[0] == "list-panes":
            return "1||"
        probing.set()
        await asyncio.Future()
        raise AssertionError("unreachable")

    monkeypatch.setattr(instance, "_tmux_output", waiting_probe)
    task = asyncio.create_task(instance._refresh_exit_status())
    await asyncio.wait_for(probing.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        # Await the task to verify cancellation escapes the diagnostic refresh.
        await task


@pytest.mark.parametrize("capture", ["async", "sync"])
@pytest.mark.parametrize(
    "reap_error", [None, RuntimeError("tmux target gone"), OSError("fork failed")]
)
async def test_exit_status_refresh_stops_at_its_grace_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture: str,
    reap_error: Exception | None,
) -> None:
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )
    clock = iter([10.0, 10.04, 10.09, 10.1])
    sleep_intervals: list[float] = []
    monkeypatch.setattr(
        terminal_mod,
        "time",
        SimpleNamespace(monotonic=lambda: next(clock), sleep=sleep_intervals.append),
    )
    probes = 0
    reap_requests = 0

    def pending(*args: str) -> str:
        nonlocal probes, reap_requests
        if args[0] == "run-shell":
            reap_requests += 1
            if reap_error is not None:
                raise reap_error
            return ""
        probes += 1
        return "1||"

    monkeypatch.setattr(instance, "_tmux_output", AsyncMock(side_effect=pending))
    monkeypatch.setattr(instance, "_tmux_output_sync", pending)
    if capture == "async":
        await instance._refresh_exit_status()
    else:
        instance._refresh_exit_status_sync()
        assert sleep_intervals == pytest.approx([0.01, 0.01])

    assert probes == 3
    assert reap_requests == 1
    assert instance.last_exit_status() is None
    assert list(clock) == []


@pytest.mark.parametrize("watcher", ["async", "threaded"])
async def test_liveness_probe_before_first_watcher_tick_still_reports_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, watcher: str
) -> None:
    """A client probe may observe a dead pane before its watcher gets a turn."""
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path / "terminal",
        running=True,
        keep_alive_after_exit=True,
    )
    create = AsyncMock(return_value=_ProcessWithStdout(stdout=b"1 2\n", returncode=0))
    monkeypatch.setattr(terminal_mod.asyncio, "create_subprocess_exec", create)
    monkeypatch.setattr(instance, "_tmux_output", AsyncMock(return_value="invalid argument\n"))
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_INTERVAL_SECONDS", 0)
    assert await instance.is_alive() is False
    exits: list[tuple[int | None, str | None]] = []

    def on_exit() -> None:
        exits.append((instance.last_exit_status(), instance.last_pane_text()))

    if watcher == "threaded":
        await asyncio.to_thread(
            instance._idle_watch_loop_threaded,
            threading.Event(),
            on_exit=on_exit,
            poll_interval_s=0,
        )
    else:
        await asyncio.wait_for(instance._idle_watch_loop(lambda: None, on_exit=on_exit), 1)

    assert exits == [(2, "invalid argument")]


@pytest.mark.parametrize("watcher", ["async", "threaded"])
async def test_explicit_close_before_first_watcher_tick_does_not_report_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, watcher: str
) -> None:
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path / "terminal",
        running=True,
    )
    exits: list[bool] = []
    monkeypatch.setattr(instance, "_tmux", AsyncMock())
    if watcher == "threaded":
        instance.start_idle_watcher_thread(on_exit=lambda: exits.append(True), poll_interval_s=1)
    else:
        instance.start_idle_watcher(lambda: None, on_exit=lambda: exits.append(True))

    await instance.close()

    assert instance.running is False
    assert exits == []


@pytest.mark.asyncio
async def test_is_alive_true_when_pane_live(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``is_alive`` reports True when the pane process is still running.

    :param tmp_path: Temporary directory for the placeholder tmux socket.
    :param monkeypatch: Pytest monkeypatch fixture.
    """

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
    ) -> _ProcessWithStdout:
        """Report a live pane (``#{pane_dead}`` -> ``0``)."""
        del cmd, stdout, stderr
        return _ProcessWithStdout(stdout=b"0\n", returncode=0)

    monkeypatch.setattr(
        terminal_mod.asyncio, "create_subprocess_exec", fake_create_subprocess_exec
    )

    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )

    assert await instance.is_alive() is True
    assert instance.running is True


class _StalledProcess:
    """A tmux probe that never answers until it's killed."""

    def __init__(self) -> None:
        self.returncode: int | None = None
        self.killed = False
        self.reaped = False

    async def communicate(self) -> tuple[bytes, bytes]:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        self.reaped = True
        self.returncode = -9
        return -9


@pytest.mark.asyncio
async def test_is_alive_kills_and_reaps_its_probe_when_cancelled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller that gives up on a stalled liveness probe leaves no tmux child behind."""
    probe = _StalledProcess()

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
    ) -> _StalledProcess:
        del cmd, stdout, stderr
        return probe

    monkeypatch.setattr(
        terminal_mod.asyncio, "create_subprocess_exec", fake_create_subprocess_exec
    )
    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(instance.is_alive(), 0.05)
    assert probe.killed and probe.reaped
    # Giving up says nothing about the terminal, so it stays running.
    assert instance.running is True


@pytest.mark.asyncio
async def test_is_alive_kills_and_reaps_a_dead_panes_capture_when_cancelled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller that gives up while a dead pane's last screen is captured leaves no tmux child."""
    capture = _StalledProcess()

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
    ) -> _ProcessWithStdout | _StalledProcess:
        del stdout, stderr
        if "list-panes" in cmd:
            return _ProcessWithStdout(stdout=b"1 2\n", returncode=0)
        return capture

    monkeypatch.setattr(
        terminal_mod.asyncio, "create_subprocess_exec", fake_create_subprocess_exec
    )
    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(instance.is_alive(), 0.05)
    assert capture.killed and capture.reaped
    # The capture didn't finish, so the exit watcher still owns marking it stopped.
    assert instance.running is True


@pytest.mark.asyncio
async def test_is_alive_preserves_running_state_when_probe_cannot_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed fork leaves liveness unknown instead of marking the pane dead."""

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
    ) -> NoReturn:
        del cmd, stdout, stderr
        raise BlockingIOError(errno.EAGAIN, "resource temporarily unavailable")

    monkeypatch.setattr(
        terminal_mod.asyncio, "create_subprocess_exec", fake_create_subprocess_exec
    )

    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )

    assert await instance.is_alive() is True
    assert instance.running is True


@pytest.mark.asyncio
async def test_is_alive_false_when_probe_start_failure_is_permanent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A permanently missing tmux binary cannot preserve optimistic liveness."""

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
    ) -> NoReturn:
        del cmd, stdout, stderr
        raise FileNotFoundError(errno.ENOENT, "tmux not found")

    monkeypatch.setattr(
        terminal_mod.asyncio, "create_subprocess_exec", fake_create_subprocess_exec
    )
    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )

    assert await instance.is_alive() is False
    assert instance.running is False


@pytest.mark.asyncio
async def test_is_alive_classifies_tmux_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmux_probe_result: tuple[bytes, bool | None],
) -> None:
    stderr, expected = tmux_probe_result
    probe = AsyncMock(return_value=_ProcessWithStdout(returncode=1, stderr=stderr))
    monkeypatch.setattr(terminal_mod.asyncio, "create_subprocess_exec", probe)
    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )

    assert await instance.is_alive() is (expected is None)
    assert instance.running is (expected is None)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["read", "send"])
@pytest.mark.parametrize("failure", ["transient-start", "transient-command", "gone"])
async def test_terminal_io_preserves_liveness_on_transient_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    failure: str,
) -> None:
    if failure == "transient-start":
        failed_probe = OSError(errno.EAGAIN, "resource temporarily unavailable")
    else:
        stderr = (
            b"no current target"
            if failure == "gone"
            else b"error connecting to socket (Connection timed out)"
        )
        failed_probe = _ProcessWithStdout(returncode=1, stderr=stderr)
    probe = AsyncMock(side_effect=[failed_probe, _ProcessWithStdout(stdout=b"recovered")])
    monkeypatch.setattr(terminal_mod.asyncio, "create_subprocess_exec", probe)
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    action = instance.read if operation == "read" else instance.send

    assert "error" in await action()
    assert instance.running is (failure != "gone")
    if failure != "gone":
        result = await action()
        assert "error" not in result
        assert instance.running
        if operation == "read":
            assert result["screen"] == "recovered"
        else:
            assert result["status"] == "sent"


@pytest.mark.asyncio
async def test_is_alive_false_when_probe_communication_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An OSError after a successful spawn is not a transient start failure."""

    class _CommunicationFailure:
        returncode = 0

        async def communicate(self) -> NoReturn:
            raise OSError(errno.EIO, "communication failed")

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
    ) -> _CommunicationFailure:
        del cmd, stdout, stderr
        return _CommunicationFailure()

    monkeypatch.setattr(
        terminal_mod.asyncio, "create_subprocess_exec", fake_create_subprocess_exec
    )
    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )

    assert await instance.is_alive() is False
    assert instance.running is False


@pytest.mark.skipif(shutil.which("tmux") is None, reason="requires a real tmux binary")
@pytest.mark.parametrize("start_on_attach", [False, True])
@pytest.mark.parametrize(
    "prompt",
    [
        "test\n",
        "test\n\n",
        "first\nsecond",
        "",
        "it's a test",
        "$(printf expanded); $HOME",
        "test",
        pytest.param(os.fsdecode(b"caf\xe9"), id="undecodable-bytes"),
        # Each would push the launch past tmux's 16KB client message cap.
        pytest.param("x" * 20000, id="oversized"),
        pytest.param('it\'s $(printf expanded) "$HOME";\n' * 600, id="oversized-shell-syntax"),
        pytest.param("界" * 6000, id="oversized-multibyte"),
        pytest.param(os.fsdecode(b"caf\xe9") * 5000, id="oversized-undecodable-bytes"),
    ],
)
async def test_launch_preserves_prompt_and_following_args_real_tmux(
    tmp_path: Path, short_tmp_parent: Path, prompt: str, start_on_attach: bool
) -> None:
    """Prompt text must stay one argument without consuming later connection flags."""
    output = tmp_path / "argv.json"
    script = (
        "import json, pathlib, sys; pathlib.Path(sys.argv[1]).write_text(json.dumps(sys.argv[2:]))"
    )
    expected = [
        prompt,
        "-c",
        'approvals_reviewer="auto_review"',
        "--remote",
        "ws://127.0.0.1:12345",
    ]
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=short_tmp_parent / "tmux.sock",
        private_dir=tmp_path,
        command=sys.executable,
        args=["-c", script, str(output), *expected],
        keep_alive_after_exit=True,
        tmux_start_on_attach=start_on_attach,
    )
    try:
        await instance.launch(cwd=tmp_path)
        launch_script_dir = instance._launch_command_tmpdir
        oversized = len(os.fsencode(prompt)) > terminal_mod._TMUX_INLINE_COMMAND_BYTES
        assert (launch_script_dir is not None) == oversized
        if start_on_attach:
            await instance._tmux("wait-for", "-S", terminal_mod._TMUX_START_ON_ATTACH_CHANNEL)
        async with asyncio.timeout(5):
            while await instance.is_alive():
                await asyncio.sleep(0.01)

        assert json.loads(output.read_text()) == expected
        assert instance.last_exit_status() == 0
    finally:
        await instance.close()
    assert launch_script_dir is None or not launch_script_dir.exists()


@pytest.mark.parametrize("failure", ["exit", "spawn", "cancelled"])
async def test_oversized_launch_script_is_private_and_removed_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """An oversized launch reaches tmux as a short command naming an owner-only script."""
    private_dir = tmp_path / "private"
    private_dir.mkdir()
    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=private_dir,
        args=["x" * 20000, os.fsdecode(b"caf\xe9")],
    )
    scripts: list[Path] = []

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
        env: dict[str, str],
    ) -> _ProcessWithStdout:
        """Check the launch argv and its script, then fail the launch."""
        del stdout, stderr, env
        assert sum(len(os.fsencode(arg)) + 1 for arg in cmd) < 16384
        shell, script = shlex.split(cmd[-1])
        assert shell == "/bin/sh"
        scripts.append(Path(script))
        assert not scripts[0].is_relative_to(private_dir)
        assert stat.S_IMODE(scripts[0].parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(scripts[0].stat().st_mode) == 0o600
        command = shlex.join([instance.command, *instance.args])
        assert scripts[0].read_bytes() == os.fsencode(f"exec {command}\n")
        if failure == "spawn":
            raise OSError(errno.ENOENT, "tmux not found")
        if failure == "cancelled":
            raise asyncio.CancelledError
        return _ProcessWithStdout(returncode=1, stderr=b"command too long")

    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(
            **(vars(asyncio) | {"create_subprocess_exec": fake_create_subprocess_exec})
        ),
    )
    expected_error = {"exit": RuntimeError, "spawn": OSError, "cancelled": asyncio.CancelledError}
    with pytest.raises(expected_error[failure]):
        await instance.launch(cwd=tmp_path)

    assert len(scripts) == 1
    assert not scripts[0].parent.exists()
    assert instance.running is False


@pytest.mark.skipif(shutil.which("tmux") is None, reason="requires a real tmux binary")
@pytest.mark.parametrize("exit_status", [0, 255, -15, -9])
@pytest.mark.parametrize(
    ("program_status_app", "close_stdio"),
    [(None, False), ("claude-code", False), ("claude-code", True)],
)
@pytest.mark.asyncio
async def test_server_survives_inner_process_exit_real_tmux(
    tmp_path: Path,
    short_tmp_parent: Path,
    exit_status: int,
    program_status_app: str | None,
    close_stdio: bool,
) -> None:
    """
    The private tmux server outlives an inner-process exit (issue #540).

    Launches a real tmux terminal whose inner command prints then exits. With
    the default ``exit-empty on`` the server would vanish and every later
    control command would fail with ``no server running``. With
    ``remain-on-exit on`` / ``exit-empty off`` the server and session must stay
    up (so control commands keep working and the dead pane stays capturable)
    while ``is_alive`` still reports the inner process as gone.

    :param tmp_path: Temporary directory for the real tmux socket.
    """
    exit_signal = tmp_path / "exit-signal"
    exit_command = f"kill -{-exit_status} $$" if exit_status < 0 else f"exit {exit_status}"
    if close_stdio:
        # Force PTY EOF before waitpid can retrieve the final exit status.
        exit_command = f"exec 0<&- 1>&- 2>&-; sleep 0.05; {exit_command}"
    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        # short_tmp_parent (not tmp_path): tmux's AF_UNIX socket path overflows
        # the macOS 103-byte cap when it embeds pytest's long tmp_path (#4279).
        socket_path=short_tmp_parent / "tmux.sock",
        private_dir=tmp_path,
        command="sh",
        args=[
            "-c",
            'printf "terminal-final-output\\n"; '
            'while [ ! -e "$1" ]; do sleep 0.02; done; '
            f'printf "terminal-exit-tail\\n"; {exit_command}',
            "sh",
            str(exit_signal),
        ],
        keep_alive_after_exit=True,
        program_status_app=program_status_app,
    )
    try:
        await instance.launch(cwd=tmp_path)
        for _ in range(250):
            frame = await instance._tmux_output("capture-pane", "-t", instance.tmux_target, "-p")
            if "terminal-final-output" in frame:
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("terminal never rendered output")
        exit_signal.touch()

        # Wait for the inner `sh` to exit. is_alive() flips running -> False
        # once the pane is dead.
        for _ in range(250):
            if not await instance.is_alive():
                break
            await asyncio.sleep(0.02)
        else:  # pragma: no cover - only on a hang/regression
            raise AssertionError("inner process never reported as exited")

        # The crux: the private tmux SERVER must still be reachable after the
        # inner process exited — has-session succeeds rather than failing with
        # "no server running on <socket>".
        probe = subprocess.run(
            [
                "tmux",
                "-S",
                str(instance.socket_path),
                "has-session",
                "-t",
                instance.tmux_target,
            ],
            capture_output=True,
            timeout=5,
        )
        assert probe.returncode == 0, (
            "tmux server/session died when the inner process exited — "
            "exit-empty/remain-on-exit were not applied: "
            f"{probe.stderr.decode().strip()!r}"
        )
        state = instance._capture_pane_state_or_none()
        assert state is not None and state[0] is True
        assert instance.last_exit_status() == (exit_status if exit_status >= 0 else None), (
            instance.last_exit_text()
        )
        signal_name = instance.last_exit_signal()
        assert (signal_name.upper().removeprefix("SIG") if signal_name else None) == {
            -15: "TERM",
            -9: "KILL",
        }.get(exit_status)
        final_frame = await instance._tmux_output(
            "capture-pane", "-t", instance.tmux_target, "-p", "-S", "-100"
        )
        assert "terminal-final-output" in final_frame
        assert "terminal-exit-tail" in final_frame
    finally:
        await instance.close()


@pytest.mark.skipif(shutil.which("tmux") is None, reason="requires a real tmux binary")
@pytest.mark.parametrize("height", [24, 40, 41, 45, 60])
@pytest.mark.parametrize("width", [20, 80])
async def test_exit_history_preserves_error_in_tall_pane_real_tmux(
    tmp_path: Path, short_tmp_parent: Path, height: int, width: int
) -> None:
    """Screen padding must not push a short startup error outside the exported tail."""
    error = "error: synthetic startup argument is invalid"
    script = f"import sys\nprint({error!r}, flush=True)\nsys.exit(2)\n"
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=short_tmp_parent / "tmux.sock",
        private_dir=tmp_path,
        command=sys.executable,
        args=["-u", "-c", script],
        keep_alive_after_exit=True,
        tmux_start_on_attach=True,
    )
    try:
        await instance.launch(cwd=tmp_path)
        await instance._tmux("resize-window", "-t", "main", "-x", str(width), "-y", str(height))
        # Release the existing launch gate only after the final geometry is applied.
        await instance._tmux("wait-for", "-S", terminal_mod._TMUX_START_ON_ATTACH_CHANNEL)
        async with asyncio.timeout(5):
            while await instance.is_alive():
                await asyncio.sleep(0.01)

        raw = instance._last_exit_snapshot
        visible_before = instance.last_pane_text()
        assert raw is not None and "\n\n\n\n" in raw
        assert instance.last_exit_status() == 2
        history = instance.last_exit_text()
        assert history is not None and error in history
        assert "Pane is dead (" in history
        exported = trim_terminal_output(sanitize_diagnostic_text(history))
        assert exported is not None and error in exported
        assert "Pane is dead (" in exported
        assert len(exported.splitlines()) <= 40
        assert len(exported) <= 4000
        assert instance._last_exit_snapshot == raw
        assert instance.last_pane_text() == visible_before
    finally:
        await instance.close()


@pytest.mark.skipif(shutil.which("tmux") is None, reason="requires a real tmux binary")
@pytest.mark.parametrize("detection", ["is_alive", "async_watcher", "threaded_watcher"])
async def test_exit_history_retains_scrolled_startup_error_real_tmux(
    tmp_path: Path,
    short_tmp_parent: Path,
    monkeypatch: pytest.MonkeyPatch,
    detection: str,
) -> None:
    """A startup error above the visible screen survives every exit detection path."""
    error = "error: unexpected argument '--invalid-test-flag' found"
    script = (
        "import sys\n"
        "print('outside-bounded-history')\n"
        "for i in range(150): print(f'old output {i}')\n"
        f"print({error!r}, file=sys.stderr)\n"
        "for i in range(30): print(f'usage detail {i}')\n"
        "print('final startup marker')\n"
        "sys.exit(2)\n"
    )
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=short_tmp_parent / "tmux.sock",
        private_dir=tmp_path,
        command=sys.executable,
        args=["-u", "-c", script],
        keep_alive_after_exit=True,
    )
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_INTERVAL_SECONDS", 0.01)
    try:
        await instance.launch(cwd=tmp_path)
        if detection == "threaded_watcher":
            exited = threading.Event()
            instance.start_idle_watcher_thread(on_exit=exited.set, poll_interval_s=0.01)
            assert await asyncio.to_thread(exited.wait, 5)
        elif detection == "async_watcher":
            exited_async = asyncio.Event()
            instance.start_idle_watcher(lambda: None, on_exit=exited_async.set)
            await asyncio.wait_for(exited_async.wait(), timeout=5)
        else:
            async with asyncio.timeout(5):
                while await instance.is_alive():
                    await asyncio.sleep(0.01)

        visible = await instance._tmux_output("capture-pane", "-t", "main", "-p")
        assert error not in visible
        assert "final startup marker" in visible
        assert instance.last_exit_status() == 2
        history = instance.last_exit_text()
        assert history is not None
        assert error in history
        assert "usage detail 0" in history
        assert "usage detail 29" in history
        assert "final startup marker" in history
        assert "outside-bounded-history" not in history
        # A concurrent screen read finishing later cannot replace the exit tail.
        instance._remember_pane_snapshot(visible)
        assert error not in (instance.last_pane_text() or "")
        assert instance.last_exit_text() == history
    finally:
        await instance.close()


@pytest.mark.skipif(shutil.which("tmux") is None, reason="requires a real tmux binary")
@pytest.mark.parametrize("detection", ["is_alive", "async_watcher", "threaded_watcher"])
@pytest.mark.parametrize("scrollback", [10000, 101])
async def test_exit_history_omits_wrapped_credential_without_its_prefix_real_tmux(
    tmp_path: Path,
    short_tmp_parent: Path,
    monkeypatch: pytest.MonkeyPatch,
    detection: str,
    scrollback: int,
) -> None:
    """A clipped credential's lowercase suffix must never become the exported tail."""
    canary = "wrappedsecretsentinel"
    script = (
        "import sys\n"
        f"sys.stdout.write('Authorization: Bearer ' + {canary!r} * 1000)\n"
        "sys.exit(2)\n"
    )
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=short_tmp_parent / "tmux.sock",
        private_dir=tmp_path,
        command=sys.executable,
        args=["-u", "-c", script],
        scrollback=scrollback,
        keep_alive_after_exit=True,
    )
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_INTERVAL_SECONDS", 0.01)
    try:
        await instance.launch(cwd=tmp_path)
        if detection == "threaded_watcher":
            exited = threading.Event()
            instance.start_idle_watcher_thread(on_exit=exited.set, poll_interval_s=0.01)
            assert await asyncio.to_thread(exited.wait, 5)
        elif detection == "async_watcher":
            exited_async = asyncio.Event()
            instance.start_idle_watcher(lambda: None, on_exit=exited_async.set)
            await asyncio.wait_for(exited_async.wait(), timeout=5)
        else:
            async with asyncio.timeout(5):
                while await instance.is_alive():
                    await asyncio.sleep(0.01)

        raw = await instance._tmux_output(
            "capture-pane", "-t", "main", "-p", "-e", "-J", "-S", "-100"
        )
        assert "Authorization" not in raw
        assert canary in raw
        # Without a complete first record, redaction alone cannot recognize the suffix.
        assert canary in (trim_terminal_output(sanitize_diagnostic_text(raw)) or "")
        visible = await instance._tmux_output("capture-pane", "-t", "main", "-p")
        assert canary in visible
        instance._remember_pane_snapshot(visible)
        assert instance.last_exit_status() == 2
        assert instance._last_exit_snapshot is None
        assert instance.last_exit_text() is None
        exported = trim_terminal_output(sanitize_diagnostic_text(instance.last_exit_text() or ""))
        assert canary not in (exported or "")
        assert exported is None
        assert canary in (instance.last_pane_text() or "")
    finally:
        await instance.close()


async def _capture_launch_argv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    keep_alive_after_exit: bool,
) -> list[str]:
    """
    Launch a terminal with mocked tmux and return the single setup argv.

    :param tmp_path: Temporary directory for the fake tmux socket.
    :param monkeypatch: Pytest monkeypatch fixture.
    :param keep_alive_after_exit: Value for the instance's opt-in flag.
    :returns: The flattened tmux launch argv.
    """
    captured: list[list[str]] = []

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
        env: dict[str, str],
    ) -> _SuccessfulProcess:
        """Capture the tmux argv and return a successful process."""
        del stdout, stderr, env
        captured.append(list(cmd))
        return _SuccessfulProcess()

    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(
            create_subprocess_exec=fake_create_subprocess_exec,
            subprocess=terminal_mod.asyncio.subprocess,
        ),
    )

    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        keep_alive_after_exit=keep_alive_after_exit,
    )
    await instance.launch(cwd=tmp_path)
    assert len(captured) == 1
    return captured[0]


async def _failed_launch_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process: _ProcessWithStdout,
) -> str:
    """Launch with a failing mocked tmux and return the raised error message."""

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
        env: dict[str, str],
    ) -> _ProcessWithStdout:
        """Check both streams are captured, then hand back the failing process."""
        del cmd, env
        assert stdout is asyncio.subprocess.PIPE
        assert stderr is asyncio.subprocess.PIPE
        return process

    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(
            **(vars(asyncio) | {"create_subprocess_exec": fake_create_subprocess_exec})
        ),
    )

    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )
    with pytest.raises(RuntimeError) as excinfo:
        await instance.launch(cwd=tmp_path)
    assert instance.running is False
    return str(excinfo.value)


async def test_launch_failure_preserves_stdout_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tmux launch failure must retain a stdout-only diagnostic."""
    message = await _failed_launch_error(
        tmp_path,
        monkeypatch,
        _ProcessWithStdout(
            returncode=1, stdout=b"new-session refused: server socket unavailable\n"
        ),
    )
    assert message == ("tmux launch failed (rc=1): new-session refused: server socket unavailable")


async def test_launch_failure_reports_stderr_before_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When both streams carry text, stderr leads and stdout is preserved."""
    message = await _failed_launch_error(
        tmp_path,
        monkeypatch,
        _ProcessWithStdout(returncode=1, stdout=b"stdout-detail\n", stderr=b"stderr-detail\n"),
    )
    assert message == "tmux launch failed (rc=1): stderr-detail; stdout-detail"


async def test_launch_failure_names_silent_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A silent tmux failure includes its return code and an explicit reason."""
    message = await _failed_launch_error(tmp_path, monkeypatch, _ProcessWithStdout(returncode=2))
    assert message == "tmux launch failed (rc=2): <tmux produced no output>"


@pytest.mark.parametrize("failure", ["thread_refused", "other_runtime", "os_error"])
async def test_clipboard_worker_refusal_preserves_terminal_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    """A refused copy worker must not prevent text work or expose the host clipboard."""
    bridge = terminal_mod.TerminalClipboardBridge(tmp_path, tmp_path / "tmux.sock")
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )
    instance._clipboard_bridge = bridge
    instance.lifecycle_trace.transfer_session("conv_clipboard_refusal")
    start = threading.Thread.start
    find = shutil.which

    def find_tmux(command: str, mode: int = os.F_OK | os.X_OK, path: str | None = None):
        return "/test/tmux" if command == "tmux" else find(command, mode, path)

    def start_worker(thread: threading.Thread) -> None:
        if thread is bridge._thread:
            if failure == "thread_refused":
                raise RuntimeError("can't start new thread")
            if failure == "other_runtime":
                raise RuntimeError("threads can only be started once")
            raise OSError(errno.EIO, "clipboard initialization failed")
        start(thread)

    spawn = AsyncMock(return_value=_SuccessfulProcess())
    monkeypatch.setattr(threading.Thread, "start", start_worker)
    monkeypatch.setattr(terminal_mod.shutil, "which", find_tmux)
    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(**(vars(asyncio) | {"create_subprocess_exec": spawn})),
    )
    try:
        with caplog.at_level(logging.WARNING, logger=terminal_mod.logger.name):
            if failure == "thread_refused":
                await instance.launch(cwd=tmp_path)
            else:
                error = RuntimeError if failure == "other_runtime" else OSError
                with pytest.raises(error):
                    await instance.launch(cwd=tmp_path)
        assert bridge._thread is None
        assert not bridge.socket_path.exists()
        degraded = [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "terminal_clipboard_unavailable"
        ]
        if failure != "thread_refused":
            spawn.assert_not_awaited()
            assert not degraded
            return
        assert instance.running is True
        spawn.assert_awaited_once()
        [record] = degraded
        assert getattr(record, "session_id", None) == "conv_clipboard_refusal"
        attributes = getattr(record, "attributes", None)
        assert isinstance(attributes, dict)
        assert attributes["clipboard_available"] is False
        assert attributes["reason"] == "thread_start_refused"
        assert attributes["terminal_launch_id"] == instance.lifecycle_trace.launch_id
        env = spawn.call_args.kwargs["env"]
        assert env["PATH"].split(os.pathsep)[0] == str(bridge.bin_dir)

        def copy_with_private_helper() -> subprocess.CompletedProcess[bytes]:
            return subprocess.run(
                [str(bridge.bin_dir / "pbcopy")],
                input=b"private text",
                capture_output=True,
                env=env,
                check=False,
                timeout=5,
            )

        copied = await asyncio.to_thread(copy_with_private_helper)
        assert copied.returncode == 1
        assert copied.stdout == b""
        assert b"Could not send text to the terminal clipboard bridge" in copied.stderr
    finally:
        await instance.close()


@pytest.mark.parametrize("launch_fails", [False, True])
async def test_launch_discards_previous_exit_diagnostics_before_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launch_fails: bool
) -> None:
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )
    instance._remember_exit_status("1 2")
    instance._exit_status_is_pending("1||TERM")
    instance._remember_exit_snapshot("0 10000\nprevious startup failure")

    async def spawn(*_args: object, **_kwargs: object) -> _ProcessWithStdout:
        assert instance.last_exit_status() is None
        assert instance.last_exit_signal() is None
        assert instance.last_exit_text() is None
        return _ProcessWithStdout(returncode=1 if launch_fails else 0, stderr=b"launch failed")

    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(**{**vars(asyncio), "create_subprocess_exec": spawn}),
    )
    if launch_fails:
        with pytest.raises(RuntimeError, match="tmux launch failed"):
            await instance.launch(cwd=tmp_path)
    else:
        await instance.launch(cwd=tmp_path)

    assert instance.last_exit_status() is None
    assert instance.last_exit_signal() is None
    assert instance.last_exit_text() is None


async def test_launch_replaces_inherited_correlation_and_resets_only_for_new_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inherited = {
        TERMINAL_INSTANCE_ID_ENV: "a" * 32,
        TERMINAL_LAUNCH_ID_ENV: "b" * 32,
        TERMINAL_LAUNCH_SESSION_ID_ENV: "synthetic-parent",
    }
    for key, value in inherited.items():
        monkeypatch.setenv(key, value)
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        env=inherited,
    )
    instance.lifecycle_trace.session_id = "synthetic-owner"
    spawn = AsyncMock(return_value=_SuccessfulProcess())
    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(
            create_subprocess_exec=spawn,
            subprocess=asyncio.subprocess,
            to_thread=asyncio.to_thread,
        ),
    )

    await instance.launch()
    first = spawn.call_args.kwargs["env"]
    assert first[TERMINAL_INSTANCE_ID_ENV] == instance.diagnostic_id
    assert first[TERMINAL_LAUNCH_SESSION_ID_ENV] == "synthetic-owner"
    assert first[TERMINAL_LAUNCH_ID_ENV] == instance.lifecycle_trace.launch_id
    assert first[TERMINAL_LAUNCH_ID_ENV] != inherited[TERMINAL_LAUNCH_ID_ENV]
    instance.lifecycle_trace.note_request("stop_session", "runner_request")
    instance.lifecycle_trace.note_exit()
    instance.lifecycle_trace.note_cleanup()

    await instance.launch()
    assert spawn.call_count == 1
    assert instance.lifecycle_trace.launch_id == first[TERMINAL_LAUNCH_ID_ENV]
    instance.running = False
    await instance.launch()
    second = spawn.call_args.kwargs["env"]
    assert spawn.call_count == 2
    assert second[TERMINAL_INSTANCE_ID_ENV] == first[TERMINAL_INSTANCE_ID_ENV]
    assert second[TERMINAL_LAUNCH_ID_ENV] != first[TERMINAL_LAUNCH_ID_ENV]
    snapshot = instance.lifecycle_trace.snapshot()
    assert snapshot["terminal_control_requests"] == []
    assert snapshot["terminal_exit_observed_at"] is None
    assert snapshot["terminal_cleanup_started_at"] is None


async def test_failed_launch_telemetry_does_not_block_or_reuse_parent_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )
    for key in (TERMINAL_INSTANCE_ID_ENV, TERMINAL_LAUNCH_ID_ENV, TERMINAL_LAUNCH_SESSION_ID_ENV):
        monkeypatch.setenv(key, "inherited-parent")

    def fail(_instance_id: str) -> dict[str, str]:
        raise OSError("diagnostic initialization failed")

    monkeypatch.setattr(instance.lifecycle_trace, "launch_environment", fail)
    spawn = AsyncMock(return_value=_SuccessfulProcess())
    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(
            create_subprocess_exec=spawn,
            subprocess=asyncio.subprocess,
            to_thread=asyncio.to_thread,
        ),
    )
    await instance.launch()
    assert instance.running
    assert not {
        TERMINAL_INSTANCE_ID_ENV,
        TERMINAL_LAUNCH_ID_ENV,
        TERMINAL_LAUNCH_SESSION_ID_ENV,
    }.intersection(spawn.call_args.kwargs["env"])


@pytest.mark.parametrize("version", [(3, 3), (3, 10)])
def test_require_supported_tmux_accepts_minimum_or_newer(
    monkeypatch: pytest.MonkeyPatch,
    version: tuple[int, int],
) -> None:
    """Managed-terminal preflight accepts tmux 3.3 and newer."""
    monkeypatch.setattr(terminal_mod.shutil, "which", lambda _: "/usr/bin/tmux")
    monkeypatch.setattr(tmux_compat, "tmux_version", lambda _: version)

    terminal_mod._require_supported_tmux()


def test_require_supported_tmux_rejects_missing_binary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing tmux is a host setup error whose message says how to fix it."""
    monkeypatch.setattr(terminal_mod.shutil, "which", lambda _: None)

    with pytest.raises(RuntimeError, match="tmux is not installed or not on PATH") as caught:
        terminal_mod._require_supported_tmux()

    assert isinstance(caught.value, terminal_mod.TmuxUnavailableError)
    assert classify_exception(caught.value) == (ErrorCategory.CONFIG, ErrorImpact.BLOCKING)
    assert "brew install tmux" in str(caught.value)
    # Desktop hosts keep the app's startup PATH, so restarting the host alone can't help.
    assert "quit and reopen the Omnigent app" in str(caught.value)


@pytest.mark.parametrize(
    ("version", "message"),
    [
        ((3, 2), "tmux 3.2 is too old"),
        (None, "Could not determine the installed tmux version"),
    ],
)
def test_require_supported_tmux_rejects_old_or_unknown_version(
    monkeypatch: pytest.MonkeyPatch,
    version: tuple[int, int] | None,
    message: str,
) -> None:
    """Managed terminals fail early unless tmux 3.3 support is confirmed."""
    monkeypatch.setattr(terminal_mod.shutil, "which", lambda _: "/usr/bin/tmux")
    monkeypatch.setattr(tmux_compat, "tmux_version", lambda _: version)

    with pytest.raises(terminal_mod.TmuxUnavailableError, match=message):
        terminal_mod._require_supported_tmux()


def test_require_supported_tmux_treats_undecodable_version_as_unknown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A ``tmux -V`` that prints invalid UTF-8 still fails as a clear host setup error."""
    tmux = tmp_path / "tmux"
    tmux.write_text("#!/bin/sh\nprintf '\\377\\n'\n")
    tmux.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))

    with pytest.raises(
        terminal_mod.TmuxUnavailableError, match="Could not determine the installed tmux version"
    ):
        terminal_mod._require_supported_tmux()


@pytest.mark.parametrize("keep_alive", [True, False])
def test_create_terminal_instance_propagates_keep_alive_after_exit(
    tmp_path: Path,
    keep_alive: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``create_terminal_instance`` carries ``keep_alive_after_exit`` from the spec
    to the instance.

    Guards the single plumbing line that wires the claude-native opt-in (#540)
    to the launch options: dropping it would silently ignore the flag and
    reintroduce the server-death cascade with no other test failing.

    :param tmp_path: Temporary directory used as the terminal cwd.
    :param keep_alive: Spec value to propagate.
    """
    monkeypatch.setattr(terminal_mod, "_require_supported_tmux", lambda: None)
    spec = TerminalEnvSpec(
        command="bash",
        os_env=OSEnvSpec(type="caller_process", cwd=str(tmp_path)),
        keep_alive_after_exit=keep_alive,
    )
    result = create_terminal_instance(name="bash", session_key="s1", spec=spec)
    try:
        assert result.instance.keep_alive_after_exit is keep_alive
        assert result.instance.sandbox_policy is None
        assert spec.os_env.sandbox is None
    finally:
        shutil.rmtree(result.instance.private_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_launch_keeps_server_alive_when_opted_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    With ``keep_alive_after_exit`` set, launch sets remain-on-exit / exit-empty
    so an inner-CLI exit can't reap the private tmux server (issue #540). ``-q``
    keeps older tmux from failing launch on an unknown option.

    :param tmp_path: Temporary directory for the fake tmux socket.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    cmd = await _capture_launch_argv(tmp_path, monkeypatch, keep_alive_after_exit=True)
    assert contains_subsequence(cmd, ["set-option", "-gq", "remain-on-exit", "on"])
    assert contains_subsequence(cmd, ["set-option", "-sq", "exit-empty", "off"])


@pytest.mark.asyncio
async def test_launch_omits_keep_alive_options_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Keeping the server alive past exit is opt-in: a default terminal must NOT
    set remain-on-exit / exit-empty, preserving the ``has-session``-means-alive
    contract for cursor / REPL / generic terminals.

    :param tmp_path: Temporary directory for the fake tmux socket.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    cmd = await _capture_launch_argv(tmp_path, monkeypatch, keep_alive_after_exit=False)
    assert not contains_subsequence(cmd, ["set-option", "-gq", "remain-on-exit", "on"])
    assert not contains_subsequence(cmd, ["set-option", "-sq", "exit-empty", "off"])


@pytest.mark.asyncio
async def test_launch_enables_tmux_mouse_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Managed terminals enable tmux mouse mode so a native attach can scroll.

    With ``mouse off`` a wheel gesture from a native ``tmux attach`` client is
    passed through to the pane program, which for an inline CLI such as Codex
    ignores it, leaving tmux's history unreachable. ``mouse on`` routes the
    wheel through tmux's ``WheelUpPane`` binding instead.

    :param tmp_path: Temporary directory for the fake tmux socket.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    cmd = await _capture_launch_argv(tmp_path, monkeypatch, keep_alive_after_exit=False)
    assert contains_subsequence(cmd, ["set-option", "-g", "mouse", "on"])
    assert not contains_subsequence(cmd, ["set-option", "-g", "mouse", "off"])


@pytest.mark.asyncio
async def test_launch_binds_page_up_scrollback_entry_point(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Managed terminals keep one route into tmux scrollback for attached users.

    The lockdown removes the prefix-key copy-mode entry points (``prefix
    None``, emptied prefix table) and native clients attach with
    ``-f /dev/null``, so a keyboard route into the formatted output above the
    viewport has to be bound explicitly. The binding must pass Page Up through
    on the alternate screen so full-screen programs keep the key.

    :param tmp_path: Temporary directory for the fake tmux socket.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    cmd = await _capture_launch_argv(tmp_path, monkeypatch, keep_alive_after_exit=False)
    assert contains_subsequence(
        cmd,
        [
            "bind-key",
            "-T",
            "root",
            "PPage",
            "if-shell",
            "-F",
            "#{alternate_on}",
            "send-keys PPage",
            "copy-mode -eu",
        ],
    )


@pytest.mark.asyncio
async def test_launch_enables_csi_u_extended_keys_quietly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Managed tmux sessions request CSI-u extended-key forwarding on launch.

    This is the tmux-side half of Shift+Enter support for capable
    native terminals: applications in the pane can receive
    ``\\x1b[13;2u`` after they request Kitty Keyboard Protocol mode.
    The ``-q`` flag is part of the assertion so older tmux versions
    that do not know these options do not fail terminal launch.

    :param tmp_path: Temporary directory used for the fake tmux socket.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    captured: list[list[str]] = []

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
        env: dict[str, str],
    ) -> _SuccessfulProcess:
        """
        Capture the tmux argv and return a successful process.

        :param cmd: Tmux command argv.
        :param stdout: Captured stdout redirection.
        :param stderr: Captured stderr redirection.
        :param env: Environment passed to the subprocess.
        :returns: A successful fake process.
        """
        del stdout, stderr, env
        captured.append(list(cmd))
        return _SuccessfulProcess()

    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(
            create_subprocess_exec=fake_create_subprocess_exec,
            subprocess=terminal_mod.asyncio.subprocess,
        ),
    )

    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )

    await instance.launch(cwd=tmp_path)

    # ``launch`` should issue one flattened tmux setup command. Zero calls
    # would mean the test never captured launch; more than one call would
    # mean the extended-key assertions below may not cover the full setup argv.
    assert len(captured) == 1
    cmd = captured[0]

    assert contains_subsequence(cmd, ["set-option", "-sq", "extended-keys", "on"])
    assert contains_subsequence(
        cmd,
        ["set-option", "-sq", "extended-keys-format", "csi-u"],
    )
    # tmux copy-mode may export selections to an attached terminal, but pane
    # applications must not be allowed to create paste buffers through OSC 52.
    assert contains_subsequence(
        cmd,
        ["set-option", "-sq", "set-clipboard", "external"],
    )


@pytest.mark.asyncio
async def test_launch_does_not_force_terminal_feature_patterns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Extended-key support must be negotiated with the attached terminal.

    Forcing ``terminal-features`` patterns would claim support based on
    a name match rather than on the user's actual terminal capability.
    Leaving that option alone keeps unsupported terminals on their
    legacy key encoding.

    :param tmp_path: Temporary directory used for the fake tmux socket.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    captured: list[list[str]] = []

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
        env: dict[str, str],
    ) -> _SuccessfulProcess:
        """
        Capture the tmux argv and return a successful process.

        :param cmd: Tmux command argv.
        :param stdout: Captured stdout redirection.
        :param stderr: Captured stderr redirection.
        :param env: Environment passed to the subprocess.
        :returns: A successful fake process.
        """
        del stdout, stderr, env
        captured.append(list(cmd))
        return _SuccessfulProcess()

    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(
            create_subprocess_exec=fake_create_subprocess_exec,
            subprocess=terminal_mod.asyncio.subprocess,
        ),
    )

    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )

    await instance.launch(cwd=tmp_path)

    # ``launch`` should issue one flattened tmux setup command. Zero calls
    # would mean the test never captured launch; more than one call would
    # mean the terminal-feature assertion below may not cover the full setup argv.
    assert len(captured) == 1
    assert "terminal-features" not in captured[0]


@pytest.mark.asyncio
async def test_launch_disables_tmux_pane_and_window_creation_controls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Managed tmux sessions remove the user-facing creation controls.

    The launcher should not leave tmux's default prefix table or
    right-click menus available, because those let an attached user
    create extra panes, windows, or sessions outside Omnigent' terminal
    registry.

    :param tmp_path: Temporary directory used for the fake tmux socket.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    captured: list[list[str]] = []

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
        env: dict[str, str],
    ) -> _SuccessfulProcess:
        """
        Capture the tmux argv and return a successful process.

        :param cmd: Tmux command argv.
        :param stdout: Captured stdout redirection.
        :param stderr: Captured stderr redirection.
        :param env: Environment passed to the subprocess.
        :returns: A successful fake process.
        """
        del stdout, stderr, env
        captured.append(list(cmd))
        return _SuccessfulProcess()

    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(
            create_subprocess_exec=fake_create_subprocess_exec,
            subprocess=terminal_mod.asyncio.subprocess,
        ),
    )

    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )

    await instance.launch(cwd=tmp_path)

    # ``launch`` should issue one flattened tmux setup command. Zero calls
    # would mean the test never captured launch; more than one call would
    # mean the lock-down assertions below may not cover the full setup argv.
    assert len(captured) == 1
    cmd = captured[0]

    assert contains_subsequence(cmd, ["set-option", "-g", "prefix", "None"])
    assert contains_subsequence(cmd, ["set-option", "-g", "prefix2", "None"])
    assert contains_subsequence(cmd, ["unbind-key", "-a", "-T", "prefix"])
    assert contains_subsequence(cmd, ["unbind-key", "-q", "-T", "root", "MouseDown3Pane"])
    assert contains_subsequence(cmd, ["unbind-key", "-q", "-T", "root", "M-MouseDown3Pane"])
    assert contains_subsequence(cmd, ["unbind-key", "-q", "-T", "root", "MouseDown3Status"])
    assert contains_subsequence(cmd, ["unbind-key", "-q", "-T", "root", "M-MouseDown3Status"])
    assert contains_subsequence(
        cmd,
        ["unbind-key", "-q", "-T", "root", "MouseDown3StatusLeft"],
    )
    assert contains_subsequence(
        cmd,
        ["unbind-key", "-q", "-T", "root", "M-MouseDown3StatusLeft"],
    )


@pytest.mark.asyncio
async def test_launch_strips_env_unset_keys_from_inherited_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``env_unset`` removes ambient parent env vars from the tmux child.

    A terminal that lists a key in ``env_unset`` must not pass that key
    through to the spawned tmux process, even when it is present in the
    parent process's environment. This is the mechanism the runner uses
    to keep ambient Databricks-SDK profile selection
    (``DATABRICKS_CONFIG_PROFILE``) out of the Claude terminal: MCP
    servers spawned by Claude inherit the tmux env, and the Databricks
    SDK's auth resolver will pick up an ambient profile in preference
    to an explicit token, sending requests with a bearer for the wrong
    workspace.

    A direct unit on ``env_unset`` is the right layer for this
    invariant: a workflow integration test would only fail when the
    downstream auth failure surfaces, while this test fails the
    moment the strip step regresses.

    :param tmp_path: Temporary directory used for the fake tmux socket.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    captured_envs: list[dict[str, str]] = []

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
        env: dict[str, str],
    ) -> _SuccessfulProcess:
        """
        Capture the env passed to tmux and return a successful process.

        :param cmd: Tmux command argv (unused by this assertion).
        :param stdout: Captured stdout redirection.
        :param stderr: Captured stderr redirection.
        :param env: Environment passed to the subprocess.
        :returns: A successful fake process.
        """
        del cmd, stdout, stderr
        captured_envs.append(dict(env))
        return _SuccessfulProcess()

    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(
            create_subprocess_exec=fake_create_subprocess_exec,
            subprocess=terminal_mod.asyncio.subprocess,
        ),
    )

    # Force the unwanted var into the parent env so the test would
    # also catch a regression where ``env_unset`` is silently dropped.
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "ambient-host-profile")
    # A benign ambient var that is NOT in env_unset — proves the strip
    # is surgical rather than a wholesale wipe. (We can't use
    # ``OMNIGENT_TMUX_SOCK`` for this any more: the sandbox hardening
    # stopped ``launch`` from advertising the control-socket path to the pane.)
    monkeypatch.setenv("OMNIGENT_BENIGN_SENTINEL", "keep-me")
    # Seed an inherited OMNIGENT_TMUX_SOCK so the negative assertion
    # below exercises ``launch``'s explicit ``env.pop`` of any ambient
    # value — not merely the fact that launch stopped *setting* it
    # (``launch`` strips both the self-set and any inherited value).
    monkeypatch.setenv("OMNIGENT_TMUX_SOCK", "/leaked/from/parent.sock")

    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        env_unset=["DATABRICKS_CONFIG_PROFILE"],
    )

    await instance.launch(cwd=tmp_path)

    # 1 = the single launch invocation. Zero would mean tmux was never
    # spawned (test setup broken); >1 would mean an extra spawn slipped
    # past env stripping and the assertion below may miss it.
    assert len(captured_envs) == 1, (
        f"Expected exactly one tmux spawn during launch(), "
        f"got {len(captured_envs)}. If 0, the fake "
        f"create_subprocess_exec was not hooked. If >1, the strip "
        f"logic may not apply uniformly across spawns."
    )
    spawned_env = captured_envs[0]

    # The core invariant: the var listed in ``env_unset`` must be
    # absent from the spawned env even though it was set on the
    # parent. A failure here means the leak path the runner relies on
    # for Claude MCP isolation is open again.
    assert "DATABRICKS_CONFIG_PROFILE" not in spawned_env, (
        "env_unset failed to strip DATABRICKS_CONFIG_PROFILE from "
        "the tmux child environment. The runner's Claude terminal "
        "relies on this strip to keep ambient profile selection out "
        "of MCP-server auth resolution; if this regresses, Claude's "
        "Databricks-backed MCPs (slack, github, etc.) will start "
        "auth-failing again whenever the parent shell sets the var."
    )

    # Sanity check that ordinary env still flows through — the strip
    # must be surgical, not a wholesale wipe. The benign ambient var
    # set above must survive since it is not in ``env_unset``.
    assert spawned_env.get("OMNIGENT_BENIGN_SENTINEL") == "keep-me", (
        "benign ambient var missing from tmux env — env_unset "
        "must remove only the listed keys, not the entire env."
    )
    # And the control-socket path must NOT be advertised to the pane
    # the tmux server is unsandboxed, so a pane that knows
    # the socket path could ``tmux -S <sock> run-shell`` out of the box.
    assert "OMNIGENT_TMUX_SOCK" not in spawned_env, (
        "OMNIGENT_TMUX_SOCK leaked into the tmux child env — the pane "
        "must not be told the unsandboxed control socket's path."
    )


@pytest.mark.asyncio
async def test_launch_default_env_unset_leaks_databricks_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Without ``env_unset``, the parent env still leaks into the tmux child.

    The companion to ``test_launch_strips_env_unset_keys_from_inherited_environment``:
    proves that the strip is opt-in via the field, not a hidden global
    behavior. If this test ever fails, an unrelated change has started
    stripping ``DATABRICKS_CONFIG_PROFILE`` from every terminal — that
    is a wider behavior change than the original fix intended and
    deserves a deliberate decision, not a silent regression.

    :param tmp_path: Temporary directory used for the fake tmux socket.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    captured_envs: list[dict[str, str]] = []

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
        env: dict[str, str],
    ) -> _SuccessfulProcess:
        """
        Capture the env passed to tmux and return a successful process.

        :param cmd: Tmux command argv (unused).
        :param stdout: Captured stdout redirection.
        :param stderr: Captured stderr redirection.
        :param env: Environment passed to the subprocess.
        :returns: A successful fake process.
        """
        del cmd, stdout, stderr
        captured_envs.append(dict(env))
        return _SuccessfulProcess()

    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(
            create_subprocess_exec=fake_create_subprocess_exec,
            subprocess=terminal_mod.asyncio.subprocess,
        ),
    )

    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "ambient-host-profile")

    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        # No ``env_unset`` — the default behavior is to inherit the
        # parent env untouched.
    )

    await instance.launch(cwd=tmp_path)

    assert len(captured_envs) == 1
    spawned_env = captured_envs[0]
    # The same value the parent set must reach the child, proving
    # the strip is gated on ``env_unset`` rather than always on.
    assert spawned_env.get("DATABRICKS_CONFIG_PROFILE") == "ambient-host-profile", (
        "Expected default launch to inherit DATABRICKS_CONFIG_PROFILE "
        "from the parent env. If this fails, some other code path "
        "is unconditionally stripping the var — the runner's "
        "explicit env_unset is no longer the single source of truth "
        "for which terminals see the profile."
    )


@pytest.mark.asyncio
async def test_launch_strips_runner_binding_token_from_tmux_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The runner tunnel binding token never reaches the tmux child env.

    Host-spawned ``claude-native`` / ``codex-native`` agents
    run their shell inside this tmux pane, so a binding token in the
    pane's env lets the agent payload impersonate the runner against the
    control-plane tunnel. The token is seeded into BOTH the parent env
    and the per-terminal ``env`` overrides, proving the strip runs after
    ``env.update(self.env)`` and so cannot be re-admitted by a spec
    author. A benign override proves the strip is surgical, not a
    wholesale wipe.

    :param tmp_path: Temporary directory used for the fake tmux socket.
    :param monkeypatch: Seeds the binding token into the parent env.
    """
    captured_envs: list[dict[str, str]] = []

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
        env: dict[str, str],
    ) -> _SuccessfulProcess:
        """
        Capture the env passed to tmux and return a successful process.

        :param cmd: Tmux command argv (unused).
        :param stdout: Captured stdout redirection.
        :param stderr: Captured stderr redirection.
        :param env: Environment passed to the subprocess.
        :returns: A successful fake process.
        """
        del cmd, stdout, stderr
        captured_envs.append(dict(env))
        return _SuccessfulProcess()

    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(
            create_subprocess_exec=fake_create_subprocess_exec,
            subprocess=terminal_mod.asyncio.subprocess,
        ),
    )

    monkeypatch.setenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, "from-parent-env")

    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        # A spec author re-admitting the token via per-terminal env must
        # not win: the strip runs after ``env.update(self.env)``.
        env={
            RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR: "from-spec-env",
            "BENIGN_TERMINAL_MARKER": "marker-value",
        },
    )

    await instance.launch(cwd=tmp_path)

    assert len(captured_envs) == 1, (
        f"Expected exactly one tmux spawn during launch(), got "
        f"{len(captured_envs)}. If 0, the fake create_subprocess_exec "
        f"was not hooked; if >1, the strip may not apply to every spawn."
    )
    spawned_env = captured_envs[0]

    # Core invariant: token absent despite being set on both the parent
    # env and the per-terminal override. Presence here means the agent's
    # in-pane shell could read the runner's control-plane credential.
    assert RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR not in spawned_env, (
        "binding token leaked into the tmux child env"
    )
    assert "from-parent-env" not in spawned_env.values()
    assert "from-spec-env" not in spawned_env.values()
    # Benign override survived — the strip is targeted at the secret.
    assert spawned_env.get("BENIGN_TERMINAL_MARKER") == "marker-value", (
        "per-terminal env override was dropped — the strip must remove "
        "only the runner-auth secret, not the whole env."
    )
    # The control-socket path must not be advertised to the
    # pane — the unsandboxed tmux server's run-shell would otherwise be
    # one ``tmux -S <sock>`` away for the agent payload in the pane.
    assert "OMNIGENT_TMUX_SOCK" not in spawned_env


@pytest.mark.parametrize("inherit_env", [False, True])
@pytest.mark.parametrize("sandbox_active", [False, True])
async def test_terminal_desktop_session_follows_sandbox_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inherit_env: bool, sandbox_active: bool
) -> None:
    from omnigent.inner.sandbox import SandboxPolicy

    session_env = {
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        "XDG_RUNTIME_DIR": "/run/user/1000",
    }
    monkeypatch.setattr("os.environ", {**session_env, "PATH": "/usr/bin:/bin"})
    spawn = AsyncMock(return_value=_SuccessfulProcess())
    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(**{**vars(asyncio), "create_subprocess_exec": spawn}),
    )
    launcher = Mock(return_value="/test/launcher")
    monkeypatch.setattr(terminal_mod, "create_exec_launcher", launcher)
    instance = TerminalInstance(
        name="bash",
        session_key="test-keyring",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        inherit_env=inherit_env,
        env={**session_env, "XDG_CONFIG_HOME": "/home/test/.config"},
        sandbox_policy=SandboxPolicy(
            backend_type="none",
            active=sandbox_active,
            read_roots=None,
            write_roots=[],
            write_files=[],
            allow_network=True,
        ),
    )

    await instance.launch(cwd=tmp_path)

    spawn.assert_awaited_once()
    env = spawn.call_args.kwargs["env"]
    if sandbox_active:
        assert launcher.call_args.kwargs["cwd"] == str(tmp_path)
        assert session_env.keys().isdisjoint(env)
    else:
        assert {name: env[name] for name in session_env} == session_env
    assert env["XDG_CONFIG_HOME"] == "/home/test/.config"


@pytest.mark.asyncio
async def test_send_chunks_long_literal_text_under_tmux_command_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Long literal text is split across multiple ``send-keys -l`` calls.

    tmux rejects any single client command over its 16KB imsg cap with
    "command too long", so an unchunked 20KB literal would be rejected
    and the text silently lost. Fails if ``send`` regresses to one
    oversized invocation, or if chunk boundaries drop, duplicate, or
    reorder characters.

    :param tmp_path: Temporary directory used for the fake tmux socket.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    captured: list[list[str]] = []

    async def fake_create_subprocess_exec(
        *cmd: str,
        stdout: object,
        stderr: object,
    ) -> _SuccessfulProcess:
        """
        Capture the tmux argv and return a successful process.

        :param cmd: Tmux command argv.
        :param stdout: Captured stdout redirection.
        :param stderr: Captured stderr redirection.
        :returns: A successful fake process.
        """
        del stdout, stderr
        captured.append(list(cmd))
        return _SuccessfulProcess()

    monkeypatch.setattr(
        terminal_mod,
        "asyncio",
        SimpleNamespace(
            create_subprocess_exec=fake_create_subprocess_exec,
            subprocess=terminal_mod.asyncio.subprocess,
            # ``send`` awaits a real 50ms settle between text and keys.
            sleep=terminal_mod.asyncio.sleep,
        ),
    )

    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
    )
    instance.running = True

    # 20,000 chars exceeds tmux's 16KB per-command cap outright — before
    # chunking this exact call failed with "command too long".
    text = "a" * 20_000
    result = await instance.send(text=text)

    assert result == {"status": "sent"}
    # 20 literal chunks (19 x 1,024 + 544) plus the trailing Enter. One
    # literal call means chunking regressed to a single rejected
    # invocation; a different count means the chunk size drifted.
    assert len(captured) == 21, (
        f"Expected 20 chunked send-keys -l calls + 1 Enter, got {len(captured)}."
    )
    literal_calls, enter_call = captured[:-1], captured[-1]
    chunks: list[str] = []
    for call in literal_calls:
        # Every chunk repeats the full literal-mode flag prefix — a chunk
        # missing ``-l`` would be interpreted as tmux key names instead
        # of literal text.
        assert contains_subsequence(call, ["send-keys", "-l", "-t", "main", "--"])
        chunk = call[-1]
        # 1,024 chars pack to at most ~4KB on tmux's wire protocol —
        # the margin under the 16KB cap this chunking exists to respect.
        assert len(chunk) <= 1_024, (
            f"send-keys -l call carries {len(chunk)} chars; oversized chunks "
            f"risk tmux's 16KB per-command cap ('command too long')."
        )
        chunks.append(chunk)
    # Character-exact reassembly across chunk boundaries: the pane must
    # receive the same stream a single invocation would have carried.
    assert "".join(chunks) == text
    assert contains_subsequence(enter_call, ["send-keys", "-t", "main", "--", "Enter"])


def test_idle_detector_honors_short_threshold_override() -> None:
    """A per-watcher ``idle_threshold_s`` override fires idle sooner.

    The claude-native status watcher passes a short threshold so the
    session flips to ``idle`` promptly after Claude stops redrawing. This
    proves the parameter is actually honored by the detector — not
    silently ignored in favour of the long module default (which would
    leave the status stuck "running", reintroducing the very lag the PTY
    approach removes).

    Both detectors get the same two identical snapshots back-to-back, so
    the only variable is the threshold. With a ~0s override, the second
    (unchanged) tick crosses the idle edge immediately because any
    elapsed monotonic time clears it. With the long module default the
    same two ticks stay below the threshold, so no idle fires.
    """
    snapshot = "claude idle prompt\n"

    # ``0.0`` override: the first tick primes the baseline, the second
    # (identical) tick clears the near-zero threshold → idle edge.
    fast = terminal_mod._IdleDetector(idle_threshold_s=0.0)
    assert fast.tick(snapshot) is False  # primes _last_snapshot baseline
    assert fast.tick(snapshot) is True  # unchanged + 0s threshold → idle

    # No override → module default (10s). Two rapid identical ticks are
    # nowhere near 10s apart, so the idle edge must NOT fire. If this
    # returned True, the threshold parameter would be doing nothing.
    default = terminal_mod._IdleDetector()
    assert default.tick(snapshot) is False  # primes baseline
    assert default.tick(snapshot) is False  # <10s elapsed → not idle


def test_idle_detector_suppress_activity_discounts_client_driven_repaint() -> None:
    """A change flagged ``suppress_activity`` is not counted as activity.

    The watcher sets ``suppress_activity`` when a web client interacted
    with the terminal within the recent window (attach/detach reflow,
    focus, mouse, keystroke). The detector must re-baseline such a change
    WITHOUT flagging ``changed_this_tick`` — otherwise a client attaching,
    detaching, focusing, clicking, or typing would flip the session to
    "running" — while a change with the flag clear still registers as
    agent activity.
    """
    detector = terminal_mod._IdleDetector()

    # Baseline.
    assert detector.tick("screen-A") is False
    assert detector.changed_this_tick is False

    # A client-driven repaint (suppress_activity=True): re-baselined, not
    # activity. If this flipped changed_this_tick True, attach/detach/
    # focus/typing would mark the session running.
    assert detector.tick("screen-B reflowed", suppress_activity=True) is False
    assert detector.changed_this_tick is False, (
        "a change within the client-interaction window must not register as PTY activity"
    )

    # A subsequent change with no recent interaction (flag clear) is real
    # agent output and DOES register — suppression must not be sticky.
    assert detector.tick("screen-C agent output") is False
    assert detector.changed_this_tick is True, (
        "agent output outside the client-interaction window must register as "
        "activity; suppression must apply only to the flagged tick"
    )


def _write_instance_dir(root: Path, name: str, owner_pid: int | None) -> Path:
    """
    Create a fake terminal instance dir under the sweep root.

    :param root: Fake temp root the sweep scans.
    :param name: Directory name, e.g. ``"omnigent-terminal-dead1"``.
    :param owner_pid: Owner pid to record, or ``None`` for no marker
        (an unrelated / pre-marker dir the sweep must not touch).
    :returns: The created directory path.
    """
    instance_dir = root / name
    instance_dir.mkdir()
    if owner_pid is not None:
        owner_claim.write_owner_claim(instance_dir)
        marker = instance_dir / "owner.pid"
        lines = marker.read_text(encoding="utf-8").splitlines()
        lines[0] = str(owner_pid)
        marker.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return instance_dir


def _dead_pid() -> int:
    """
    Return the pid of a real process that has already exited.

    Spawning and reaping a child guarantees ``os.kill(pid, 0)`` raises
    ``ProcessLookupError`` for it (modulo astronomically unlikely
    immediate pid reuse), which is the reaper's definition of a dead
    owner.

    :returns: A pid with no live process behind it.
    """
    import subprocess
    import sys

    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def test_reap_orphaned_terminals_reaps_only_dead_owner_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The orphan sweep removes dead-owner dirs and nothing else.

    Three instance dirs: a dead owner (must be reaped — this is the
    leak the sweep exists for: detached tmux outliving a SIGKILL'd
    runner), a live owner (another runner's terminal — must survive),
    and no marker (unknown provenance — must survive). None has a tmux
    socket, so ``kill-server`` must never be invoked; the subprocess
    stub raises if it is.

    :param tmp_path: Fake temp root the sweep scans.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """

    def _raise_if_called(*args: object, **kwargs: object) -> None:
        """Fail the test if kill-server runs with no socket present."""
        raise AssertionError(f"kill-server must not run without a socket: {args} {kwargs}")

    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: tmp_path)
    monkeypatch.setattr(terminal_mod, "_tmux_available", lambda: True)
    monkeypatch.setattr(
        terminal_mod,
        "subprocess",
        SimpleNamespace(run=_raise_if_called, TimeoutExpired=TimeoutError),
    )
    dead_dir = _write_instance_dir(tmp_path, "omnigent-terminal-dead1", _dead_pid())
    live_dir = _write_instance_dir(tmp_path, "omnigent-terminal-live1", os.getpid())
    unmarked_dir = _write_instance_dir(tmp_path, "omnigent-terminal-old1", None)

    reaped = terminal_mod.reap_orphaned_terminals()

    # Exactly the dead-owner dir is reaped. 0 means the dead-owner
    # detection regressed (the CI leak returns); >1 means a live or
    # unknown terminal was destroyed.
    assert reaped == 1
    assert not dead_dir.exists()
    assert live_dir.exists()
    assert unmarked_dir.exists()


def test_reap_orphaned_terminals_kills_server_for_dead_owner_socket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A dead-owner instance with a socket gets ``tmux kill-server``.

    Removing the dir alone leaves the detached tmux server running on
    the unlinked socket — the actual resource leak — so the sweep must
    issue ``kill-server`` against that socket before deleting.

    :param tmp_path: Fake temp root the sweep scans.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    kill_calls: list[list[str]] = []

    def _record_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        """Record the kill-server argv and report success."""
        kill_calls.append(list(argv))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: tmp_path)
    monkeypatch.setattr(terminal_mod, "_tmux_available", lambda: True)
    monkeypatch.setattr(
        terminal_mod,
        "subprocess",
        SimpleNamespace(run=_record_run, TimeoutExpired=TimeoutError),
    )
    dead_dir = _write_instance_dir(tmp_path, "omnigent-terminal-dead2", _dead_pid())
    socket_path = dead_dir / "tmux.sock"
    socket_path.touch()

    reaped = terminal_mod.reap_orphaned_terminals()

    assert reaped == 1
    assert not dead_dir.exists()
    # kill-server targeted exactly this instance's socket; a missing
    # call means the tmux server (the real leak) survives dir removal.
    assert kill_calls == [["tmux", "-S", str(socket_path), "kill-server"]]


def test_reap_orphaned_terminals_logs_what_it_killed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The sweep logs the socket and owner pid of each terminal it reaps.

    The socket path is the join key against the owning session's
    "no server running on <socket>" exit, so a reaped terminal can be
    tied to the session it failed rather than read as an unexplained loss.

    :param tmp_path: Fake temp root the sweep scans.
    :param monkeypatch: Pytest monkeypatch fixture.
    :param caplog: Captures emitted log records.
    :returns: None.
    """
    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: tmp_path)
    monkeypatch.setattr(terminal_mod, "_tmux_available", lambda: True)
    monkeypatch.setattr(
        terminal_mod,
        "subprocess",
        SimpleNamespace(
            run=lambda *a, **k: SimpleNamespace(returncode=0), TimeoutExpired=TimeoutError
        ),
    )
    dead_pid = _dead_pid()
    dead_dir = _write_instance_dir(tmp_path, "omnigent-terminal-dead3", dead_pid)
    socket_path = dead_dir / "tmux.sock"
    socket_path.touch()

    with caplog.at_level(logging.WARNING, logger=terminal_mod.logger.name):
        assert terminal_mod.reap_orphaned_terminals() == 1

    reap_logs = [r.getMessage() for r in caplog.records if "orphan sweep reaped" in r.getMessage()]
    assert len(reap_logs) == 1
    # The instance dir, socket (the join key), and owner pid are recorded.
    assert dead_dir.name in reap_logs[0]
    assert str(socket_path) in reap_logs[0]
    assert str(dead_pid) in reap_logs[0]
    # A socket existed, so the line must not claim it was already gone.
    assert "already gone" not in reap_logs[0]


def test_reap_orphaned_terminals_logs_reap_when_socket_is_already_gone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A socketless orphan's reap log says the socket was already gone.

    No tmux server existed for such a dir, so the log must not imply one
    was killed while still recording the dir, socket path, and owner pid.

    :param tmp_path: Fake temp root the sweep scans.
    :param monkeypatch: Pytest monkeypatch fixture.
    :param caplog: Captures emitted log records.
    :returns: None.
    """
    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: tmp_path)
    monkeypatch.setattr(terminal_mod, "_tmux_available", lambda: True)
    kill_calls: list[list[str]] = []
    monkeypatch.setattr(
        terminal_mod,
        "subprocess",
        SimpleNamespace(
            run=lambda *a, **k: kill_calls.append(list(a[0])) or SimpleNamespace(returncode=0),
            TimeoutExpired=TimeoutError,
        ),
    )
    dead_pid = _dead_pid()
    dead_dir = _write_instance_dir(tmp_path, "omnigent-terminal-dead4", dead_pid)

    with caplog.at_level(logging.WARNING, logger=terminal_mod.logger.name):
        assert terminal_mod.reap_orphaned_terminals() == 1

    assert kill_calls == []
    reap_logs = [r.getMessage() for r in caplog.records if "orphan sweep reaped" in r.getMessage()]
    assert len(reap_logs) == 1
    assert dead_dir.name in reap_logs[0]
    assert str(dead_dir / "tmux.sock") in reap_logs[0]
    assert str(dead_pid) in reap_logs[0]
    # No server existed, and the wording must say so.
    assert "already gone" in reap_logs[0]


@pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"),
    reason="sandbox backends only resolve on Linux (bwrap) or macOS (seatbelt)",
)
def test_create_terminal_instance_denies_control_socket_but_keeps_private_dir_writable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A sandboxed terminal keeps its ``private_dir`` writable yet denies
    the pane access to the tmux control socket inside it.

    The socket must stay at ``private_dir/tmux.sock`` so the
    orphan-reaper (which kills ``<instance-dir>/tmux.sock``) still
    works, and ``private_dir`` must remain a write root so a forked
    workspace is usable. The escape is closed instead by adding the
    socket to ``deny_unix_socket_paths`` — bwrap masks it with
    /dev/null and seatbelt emits a unix-socket deny. We assert all
    three facts on the resolved policy at once because they are
    co-dependent: dropping any one re-opens the escape or breaks
    usability.
    """
    import shutil

    # Construction enforces tmux compatibility but does not launch tmux.
    monkeypatch.setattr(terminal_mod, "_require_supported_tmux", lambda: None)

    backend_type = "linux_bwrap" if sys.platform == "linux" else "darwin_seatbelt"
    spec = TerminalEnvSpec(
        command="bash",
        os_env=OSEnvSpec(
            type="caller_process",
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(type=backend_type),
        ),
    )

    result = create_terminal_instance(name="bash", session_key="s1", spec=spec)
    instance = result.instance
    try:
        assert instance.socket_path.parent == instance.private_dir, (
            "socket must live inside private_dir so reap_orphaned_terminals "
            "(which kills <instance-dir>/tmux.sock) can still reach it"
        )
        policy = instance.sandbox_policy
        assert policy is not None and policy.active, "expected an active sandbox policy"

        resolved_sock = instance.socket_path.resolve(strict=False)
        resolved_private = instance.private_dir.resolve(strict=False)

        assert policy.deny_unix_socket_paths is not None
        assert resolved_sock in policy.deny_unix_socket_paths, (
            "tmux control socket was not added to the sandbox deny list — "
            "the pane could connect to the unsandboxed server and run-shell out"
        )
        assert resolved_private in policy.write_roots, (
            "private_dir dropped from write roots — a forked workspace would "
            "become read-only inside the pane"
        )
    finally:
        shutil.rmtree(instance.private_dir, ignore_errors=True)


@pytest.fixture
def terminal_proxy_ca(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep terminal relay certificates separate from the host's cached CA."""
    prepare_isolated_egress_ca(tmp_path / "ca", monkeypatch)


@pytest.mark.parametrize("allow_private", [False, True])
async def test_terminal_model_relay_honors_private_opt_in_without_egress_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal_proxy_ca: None,
    allow_private: bool,
) -> None:
    """Automatic model access retains the spec's private-destination policy."""
    policy = SandboxPolicy("linux_bwrap", True, [tmp_path], [tmp_path], [], False)
    # Resolve a policy without requiring an installed OS sandbox or launching tmux.
    monkeypatch.setattr(terminal_mod, "_require_supported_tmux", lambda: None)
    monkeypatch.setattr("omnigent.inner.os_env.resolve_sandbox", lambda *_: policy)
    created = create_terminal_instance(
        "shell",
        "main",
        TerminalEnvSpec(),
        parent_os_env_spec=OSEnvSpec(
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(
                allow_network=False,
                egress_allow_private_destinations=allow_private,
            ),
        ),
    )
    instance = created.instance
    instance.model_access = ClaudeModelAccess(
        "https://127.0.0.1", "authorization", lambda: "parent-only-key"
    )
    try:
        assert not instance.egress_rules
        assert instance.sandbox_policy is not None
        instance._bootstrap_egress_proxy(instance.sandbox_policy, {})
        assert instance._egress_handle is not None
        proxy = instance._egress_handle._proxy
        # Exercise the real guard: replacing it would hide a dropped opt-in.
        if allow_private:
            assert await proxy._assert_destination_allowed("127.0.0.1", 443) is None
        else:
            with pytest.raises(PermissionError, match="egress_allow_private_destinations"):
                await proxy._assert_destination_allowed("127.0.0.1", 443)
    finally:
        await instance.close()


async def test_terminal_profile_credential_resolves_during_async_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminal_proxy_ca: None
) -> None:
    """The terminal starts its signer after minting a parent-only profile credential."""
    credential = "parent-only-key"
    access = ClaudeModelAccess(
        "https://model.test",
        "authorization",
        lambda: asyncio.run(asyncio.sleep(0, result=credential)),
    )
    instance = TerminalInstance(
        "shell",
        "main",
        tmp_path / "terminal/tmux.sock",
        tmp_path / "terminal",
        env={"MODEL_ALIAS": credential},
        sandbox_policy=SandboxPolicy("linux_bwrap", True, [tmp_path], [tmp_path], [], False),
        model_access=access,
    )
    spawn = AsyncMock(return_value=_SuccessfulProcess())
    monkeypatch.setattr(terminal_mod.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(
        terminal_mod, "create_exec_launcher", lambda *_args, **_kwargs: "/test/launcher"
    )
    monkeypatch.setattr(instance, "_tmux_base_cmd", lambda path_env=None: ["tmux"])
    try:
        await instance.launch(cwd=tmp_path)
        environment = spawn.call_args.kwargs["env"]
        assert environment["ANTHROPIC_AUTH_TOKEN"] == access.placeholder
        assert credential not in str(environment)
        assert instance._egress_handle is not None
    finally:
        instance.running = False
        await instance.close()


async def test_terminal_cancel_waits_for_egress_bootstrap_before_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation cannot leave a proxy starting after its owner has cleaned up."""
    started = threading.Event()
    release = threading.Event()
    events: list[str] = []
    instance = TerminalInstance(
        "shell",
        "main",
        tmp_path / "terminal/tmux.sock",
        tmp_path / "terminal",
        sandbox_policy=SandboxPolicy("linux_bwrap", True, [tmp_path], [tmp_path], [], False),
        egress_rules=["POST model.test/v1/messages"],
    )

    def bootstrap(policy: SandboxPolicy, env: dict[str, str]) -> SandboxPolicy:
        started.set()
        assert release.wait(timeout=5)
        events.append("started")
        return policy

    monkeypatch.setattr(instance, "_bootstrap_egress_proxy", bootstrap)
    monkeypatch.setattr(instance, "_stop_network_brokers", lambda: events.append("stopped"))
    launch = asyncio.create_task(instance.launch(cwd=tmp_path))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        launch.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await launch
        assert events == ["started", "stopped"]
    finally:
        release.set()


async def test_terminal_cancel_waits_for_launcher_validation_and_removes_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late launcher result belongs to the cancelled terminal, not a future launch."""
    started = threading.Event()
    release = threading.Event()
    launcher_path = tmp_path / "launcher.sh"
    private_dir = tmp_path / "terminal"
    private_dir.mkdir()
    instance = TerminalInstance(
        "shell",
        "main",
        private_dir / "tmux.sock",
        private_dir,
        sandbox_policy=SandboxPolicy("linux_bwrap", True, [tmp_path], [tmp_path], [], False),
    )
    stopped: list[bool] = []

    def validate_and_create(*_args: object, **_kwargs: object) -> str:
        started.set()
        assert release.wait(timeout=5)
        launcher_path.write_text("#!/bin/sh\n", encoding="utf-8")
        return str(launcher_path)

    monkeypatch.setattr(terminal_mod, "create_exec_launcher", validate_and_create)
    monkeypatch.setattr(instance, "_stop_network_brokers", lambda: stopped.append(True))
    launch = asyncio.create_task(instance.launch(cwd=tmp_path))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        heartbeat = asyncio.Event()
        asyncio.get_running_loop().call_soon(heartbeat.set)
        await asyncio.wait_for(heartbeat.wait(), timeout=1)
        launch.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await launch
        assert not launcher_path.exists()
        assert stopped == [True]
    finally:
        release.set()
        if not launch.done():
            launch.cancel()
            with pytest.raises(asyncio.CancelledError):
                await launch


def test_failed_terminal_fork_removes_partially_created_private_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    private_dir = tmp_path / "private"
    private_dir.mkdir()
    monkeypatch.setattr(terminal_mod, "_require_supported_tmux", lambda: None)
    monkeypatch.setattr(terminal_mod.tempfile, "mkdtemp", lambda **_kwargs: str(private_dir))

    def fail_copy(*_args: object) -> None:
        raise OSError("copy failed")

    monkeypatch.setattr(terminal_mod, "_copy_tree", fail_copy)
    spec = TerminalEnvSpec(
        command="cat",
        os_env=OSEnvSpec(cwd=str(tmp_path), fork=True),
    )
    with pytest.raises(OSError, match="copy failed"):
        create_terminal_instance("shell", "main", spec)
    assert not private_dir.exists()


@pytest.mark.parametrize("spawn_fails", [False, True])
async def test_terminal_launcher_is_owned_until_close_or_spawn_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawn_fails: bool
) -> None:
    private_dir = tmp_path / "terminal"
    private_dir.mkdir()
    launcher_path = tmp_path / "launcher.sh"
    instance = TerminalInstance(
        "shell",
        "main",
        private_dir / "tmux.sock",
        private_dir,
        args=["x" * 20000],
        sandbox_policy=SandboxPolicy("linux_bwrap", True, [tmp_path], [tmp_path], [], False),
    )

    def create_launcher(*_args: object, **_kwargs: object) -> str:
        launcher_path.write_text("#!/bin/sh\n", encoding="utf-8")
        return str(launcher_path)

    monkeypatch.setattr(terminal_mod, "create_exec_launcher", create_launcher)
    monkeypatch.setattr(instance, "_tmux_base_cmd", lambda path_env=None: ["tmux"])
    monkeypatch.setattr(instance, "_tmux", AsyncMock())
    if spawn_fails:
        monkeypatch.setattr(
            terminal_mod.asyncio,
            "create_subprocess_exec",
            AsyncMock(side_effect=FileNotFoundError("tmux")),
        )
    else:
        monkeypatch.setattr(
            terminal_mod.asyncio,
            "create_subprocess_exec",
            AsyncMock(return_value=_SuccessfulProcess()),
        )
    relaunched_script_dir: Path | None = None
    try:
        if spawn_fails:
            with pytest.raises(FileNotFoundError, match="tmux"):
                await instance.launch(cwd=tmp_path)
            assert not launcher_path.exists()
        else:
            await instance.launch(cwd=tmp_path)
            assert launcher_path.exists()
            first_script_dir = instance._launch_command_tmpdir
            assert first_script_dir is not None and first_script_dir.exists()
            instance.running = False  # The pane exited, so the next launch is a relaunch.
            await instance.launch(cwd=tmp_path)
            assert launcher_path.exists()
            assert not first_script_dir.exists()
            relaunched_script_dir = instance._launch_command_tmpdir
            assert relaunched_script_dir is not None and relaunched_script_dir.exists()
    finally:
        await instance.close()
    assert not launcher_path.exists()
    assert relaunched_script_dir is None or not relaunched_script_dir.exists()


@pytest.mark.parametrize("broker_kind", ["git_ssh", "tcp_egress"])
async def test_terminal_cancel_waits_for_optional_broker_before_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broker_kind: str
) -> None:
    started = threading.Event()
    release = threading.Event()
    policy = SandboxPolicy("linux_bwrap", True, [tmp_path], [tmp_path], [], False)
    if broker_kind == "git_ssh":
        policy = replace(
            policy,
            git_ssh=[
                GitSshBinding(
                    "git.test", 22, "git", "repo", frozenset({"read"}), "key", "known_hosts"
                )
            ],
        )
    else:
        policy = replace(policy, tcp_egress=[TcpEgressRoute("database", "db.test", 5432)])
    instance = TerminalInstance(
        "shell", "main", tmp_path / "tmux.sock", tmp_path, sandbox_policy=policy
    )
    stopped: list[bool] = []

    def bootstrap(_policy: SandboxPolicy, _env: dict[str, str]) -> SandboxPolicy:
        started.set()
        assert release.wait(timeout=5)
        return policy

    monkeypatch.setattr(instance, f"_bootstrap_{broker_kind}", bootstrap)
    monkeypatch.setattr(instance, "_stop_network_brokers", lambda: stopped.append(True))
    launch = asyncio.create_task(instance.launch(cwd=tmp_path))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        heartbeat = asyncio.Event()
        asyncio.get_running_loop().call_soon(heartbeat.set)
        await asyncio.wait_for(heartbeat.wait(), timeout=1)
        launch.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await launch
        assert stopped == [True]
    finally:
        release.set()


async def test_terminal_model_relay_restores_thinking_only_for_selected_gateway(
    tmp_path: Path,
    terminal_proxy_ca: None,
) -> None:
    """The terminal's signer restores thinking without changing ordinary egress."""
    access = ClaudeModelAccess(
        "https://gateway.test/anthropic", "authorization", lambda: "parent-only-key"
    )
    instance = TerminalInstance(
        "shell",
        "main",
        tmp_path / "terminal/tmux.sock",
        tmp_path / "terminal",
        model_access=access,
        egress_rules=["POST other.test/**"],
    )
    policy = SandboxPolicy("linux_bwrap", True, [tmp_path], [tmp_path], [], False)
    body = json.dumps(
        {
            "model": "databricks-claude-opus-4-8",
            "thinking": {"type": "adaptive"},
            "messages": [{"role": "user", "content": "hello"}],
        }
    ).encode()
    try:
        instance._bootstrap_egress_proxy(policy, {})
        assert instance._egress_handle is not None
        proxy = instance._egress_handle._proxy
        signed = proxy._reconstruct_request(
            bearer_token="parent-only-key",
            method="POST",
            connect_host=access.host,
            sni_host=access.host,
            request_host=access.host,
            target="/anthropic/v1/messages?beta=true",
            headers=[
                ("Authorization", f"Bearer {access.placeholder}"),
                ("Content-Type", "application/json"),
            ],
            body=body,
        )
        expected = json.loads(body)
        expected["thinking"]["display"] = "summarized"
        assert json.loads(signed.body) == expected
        assert signed.header("Content-Length") == str(len(signed.body))
        assert signed.header("Authorization") == "Bearer parent-only-key"

        for host, path in (
            ("other.test", "/anthropic/v1/messages"),
            (access.host, "/v1/messages"),
            (access.host, "/anthropic/v1/messages/count_tokens"),
        ):
            headers = f"Content-Length: {len(body)}\r\n\r\n".encode()
            assert proxy._transform_request_body("POST", host, 443, path, headers, body) == (
                headers,
                body,
            )
    finally:
        await instance.close()


@pytest.mark.asyncio
async def test_terminal_model_relay_rejects_missing_or_wrong_placeholder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal_proxy_ca: None,
) -> None:
    """A terminal's unauthenticated proxy port cannot resolve model credentials alone."""
    credential = Mock(return_value="parent-only-key")
    access = ClaudeModelAccess("https://model.test", "x-api-key", credential)
    instance = TerminalInstance(
        "shell",
        "main",
        tmp_path / "terminal/tmux.sock",
        tmp_path / "terminal",
        model_access=access,
    )
    policy = SandboxPolicy("linux_bwrap", True, [tmp_path], [tmp_path], [], False)
    environment: dict[str, str] = {}
    relay: subprocess.Popen[str] | None = None
    try:
        instance._bootstrap_egress_proxy(policy, environment)
        handle = instance._egress_handle
        assert handle is not None
        assert environment["ANTHROPIC_AUTH_TOKEN"] == access.placeholder
        assert "@" not in environment["HTTPS_PROXY"]
        monkeypatch.setattr(
            handle._proxy, "_assert_destination_allowed", AsyncMock(return_value="127.0.0.1")
        )
        credential.reset_mock()
        relay_code = (
            "import json, sys; from omnigent.inner.egress.relay import start_relay; "
            "ready = start_relay(int(sys.argv[1]), sys.argv[2]); assert ready.wait(5); "
            "print(json.dumps({'status': 'READY'}), flush=True); sys.stdin.read()"
        )
        relay = subprocess.Popen(
            [sys.executable, "-c", relay_code, str(handle.relay_port), str(handle.socket_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert relay.stdout is not None
        assert read_json_line(relay.stdout, timeout_s=10) == {"status": "READY"}
        trust = ssl.create_default_context(cafile=str(handle.ca_bundle_path))
        async with httpx.AsyncClient(
            proxy=f"http://127.0.0.1:{handle.relay_port}",
            verify=trust,
            trust_env=False,
            timeout=5,
        ) as client:
            for headers in ({}, {"x-api-key": "wrong"}):
                response = await client.post(
                    "https://model.test/v1/messages",
                    json={"model": "claude-test", "messages": []},
                    headers=headers,
                )
                assert response.status_code == 403
        credential.assert_not_called()
    finally:
        if relay is not None:
            terminate_process(relay, timeout_s=5)
        await instance.close()


# ── UTF-8 locale default for native TUI panes (issue #2427) ──────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("C.UTF-8", True),
        ("en_US.UTF-8", True),
        ("en_US.utf8", True),
        ("en_US.UTF8", True),
        ("de_DE.UTF-8@euro", True),
        ("C", False),
        ("POSIX", False),
        ("en_US", False),
        ("en_US.ISO-8859-1", False),
        ("", False),
        (None, False),
    ],
)
def test_is_utf8_locale_value(value: str | None, expected: bool) -> None:
    """Only a UTF-8 codeset (after the dot) counts, case/separator-insensitive."""
    assert _is_utf8_locale_value(value) is expected


def test_has_utf8_locale_lc_all_overrides_lang() -> None:
    """A non-empty LC_ALL wins over LANG per POSIX precedence."""
    # LC_ALL UTF-8 beats a non-UTF-8 LANG.
    assert _has_utf8_locale({"LC_ALL": "C.UTF-8", "LANG": "C"}) is True
    # A pinned non-UTF-8 LC_ALL shadows an otherwise-UTF-8 LANG.
    assert _has_utf8_locale({"LC_ALL": "C", "LANG": "en_US.UTF-8"}) is False
    # Empty LC_ALL falls through to LANG.
    assert _has_utf8_locale({"LC_ALL": "", "LANG": "en_US.UTF-8"}) is True


def test_has_utf8_locale_ignores_lc_ctype() -> None:
    """The affected CLIs read LC_ALL/LANG directly; a UTF-8 LC_CTYPE alone
    (the CoDA container repro: empty LANG, unset LC_ALL) is not a signal."""
    assert _has_utf8_locale({"LC_CTYPE": "C.UTF-8", "LANG": ""}) is False


def test_apply_utf8_locale_default_fixes_repro_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The repro env (LC_CTYPE=C.UTF-8, empty LANG, no LC_ALL) gets C.UTF-8."""
    monkeypatch.setattr(terminal_mod, "IS_WINDOWS", False)
    env = {"LC_CTYPE": "C.UTF-8", "LANG": ""}
    _apply_utf8_locale_default(env)
    assert env["LANG"] == "C.UTF-8"
    assert env["LC_ALL"] == "C.UTF-8"
    # LC_CTYPE is left untouched.
    assert env["LC_CTYPE"] == "C.UTF-8"


def test_apply_utf8_locale_default_preserves_operator_locale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An operator-provided UTF-8 locale is left exactly as-is."""
    monkeypatch.setattr(terminal_mod, "IS_WINDOWS", False)
    env = {"LANG": "en_US.UTF-8"}
    _apply_utf8_locale_default(env)
    assert env["LANG"] == "en_US.UTF-8"
    assert "LC_ALL" not in env


def test_apply_utf8_locale_default_corrects_pinned_non_utf8_lc_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pinned non-UTF-8 LC_ALL is corrected to C.UTF-8."""
    monkeypatch.setattr(terminal_mod, "IS_WINDOWS", False)
    env = {"LC_ALL": "C", "LANG": "C"}
    _apply_utf8_locale_default(env)
    assert env["LANG"] == "C.UTF-8"
    assert env["LC_ALL"] == "C.UTF-8"


def test_apply_utf8_locale_default_noop_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No-op on Windows: tmux panes are POSIX-only, and forcing a locale onto
    a Windows operator's env would be wrong."""
    monkeypatch.setattr(terminal_mod, "IS_WINDOWS", True)
    env = {"LANG": ""}
    _apply_utf8_locale_default(env)
    assert "LC_ALL" not in env
    assert env["LANG"] == ""


@pytest.mark.asyncio
async def test_read_join_wrapped_asks_tmux_to_join_wrapped_rows(tmp_path: Path) -> None:
    """
    ``read(join_wrapped=True)`` captures with ``-J`` so a token wider than the
    80-column pane (a sign-in address) reads back as one line; the default
    read is unchanged.
    """
    instance = TerminalInstance(
        name="runtime",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=True,
    )
    calls: list[tuple[str, ...]] = []

    async def _tmux_output(*args: str) -> str:
        calls.append(args)
        return "open https://signin.example.com/device?user_code=ABCDEFGH"

    instance._tmux_output = _tmux_output  # type: ignore[method-assign]

    plain = await instance.read()
    joined = await instance.read(join_wrapped=True)

    assert calls[0] == ("capture-pane", "-t", instance.tmux_target, "-p")
    assert calls[1] == ("capture-pane", "-t", instance.tmux_target, "-p", "-J")
    assert plain["screen"] == joined["screen"]
    assert "https://signin.example.com/device?user_code=ABCDEFGH" in joined["screen"]


def _operand_after_marker(call: tuple[str, ...]) -> str:
    """The operand after ``--``; fails if the call has no ``--`` or more than one operand."""
    assert call[0] == "send-keys", call
    marker = call.index("--")
    assert len(call) == marker + 2, call
    return call[marker + 1]


async def _send_operands(text: str | None, keys: str) -> list[tuple[str, ...]]:
    """Run ``send`` on a bare instance and return every tmux argv it issued."""
    calls: list[tuple[str, ...]] = []

    async def fake_tmux(*args: str) -> None:
        calls.append(args)

    instance = TerminalInstance(
        name="operands",
        session_key="main",
        socket_path=Path("/tmp") / "tmux.sock",
        private_dir=Path("/tmp") / "private",
    )
    instance.running = True
    instance.wake_idle_watcher = Mock()
    instance._tmux = fake_tmux  # type: ignore[method-assign]
    result = await instance.send(text, keys=keys)
    assert result == {"status": "sent"}, result
    return calls


def test_tmux_literal_arg_escapes_only_a_trailing_semicolon() -> None:
    """A trailing ``;`` is escaped so tmux does not end the command at it."""
    from omnigent.inner.terminal import _tmux_literal_arg

    assert _tmux_literal_arg("ls;") == r"ls\;"
    assert _tmux_literal_arg(";") == r"\;"
    assert _tmux_literal_arg(r"a\;") == r"a\\;"
    for value in ("", "echo hi", "a;b", "-N 5", "#(id)", "Enter"):
        assert _tmux_literal_arg(value) == value, value


async def test_send_types_option_like_text_as_a_single_operand() -> None:
    """Text that looks like tmux options reaches the pane literally after ``--``."""
    from omnigent.inner.terminal import _tmux_literal_arg

    for text in ("-N 2 -X", "-t other", "x;"):
        calls = await _send_operands(text, keys="")
        assert len(calls) == 1, text
        assert calls[0][:5] == ("send-keys", "-l", "-t", "main", "--"), text
        assert _operand_after_marker(calls[0]) == _tmux_literal_arg(text), text


async def test_send_presses_option_like_key_names_as_operands() -> None:
    """Key names that look like tmux options are operands after ``--``, not options."""
    calls = await _send_operands(None, keys="-N ; Enter")
    assert [_operand_after_marker(call) for call in calls] == ["-N", r"\;", "Enter"]


async def test_send_chunks_each_carry_the_end_of_options_marker() -> None:
    """Every chunk of long literal text, and each key name, follows a ``--``."""
    from omnigent.inner.terminal import (
        _SEND_KEYS_LITERAL_CHARS_PER_CALL,
    )

    text = "a" * (_SEND_KEYS_LITERAL_CHARS_PER_CALL - 1) + ";" + "-b"
    calls = await _send_operands(text, keys="Enter")
    operands = [_operand_after_marker(call) for call in calls]
    assert operands[0] == "a" * (_SEND_KEYS_LITERAL_CHARS_PER_CALL - 1) + r"\;"
    assert operands[1:] == ["-b", "Enter"]
