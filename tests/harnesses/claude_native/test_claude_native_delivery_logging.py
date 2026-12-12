"""Delivery diagnostics distinguish missing evidence from a submitted prompt."""

from __future__ import annotations

import contextlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.debug_logging import current_session_id_scope, record_to_row
from omnigent.harnesses.claude_native import bridge, delivery_diagnostics
from omnigent.native.input_diagnostics import input_delivery_scope


@pytest.mark.parametrize(
    ("scenario", "verification", "outcome"),
    [
        ("normal", "draft_absent", "returned"),
        ("session_fallback", "draft_absent", "returned"),
        ("unknown_command", "draft_absent", "returned"),
        ("blank_line", "unverified", "returned"),
        ("retry", "draft_absent", "returned"),
        ("timeout", "draft_still_present", "error"),
        ("empty_capture", "inconclusive_capture", "error"),
        ("missing_glyph", "inconclusive_capture", "returned"),
        ("transport_error", "not_started", "error"),
        ("observation_error", "not_started", "returned"),
        ("startup_error", "not_started", "error"),
        ("pending_before_paste", "not_started", "error"),
        ("pending_before_submit", "not_started", "error"),
        ("cancelled", "not_started", "interrupted"),
    ],
)
def test_delivery_diagnostics(
    scenario: str,
    verification: str,
    outcome: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "private customer prompt"
    if scenario == "unknown_command":
        secret = "/private-customer-command"
    content = "\n" + secret if scenario == "blank_line" else secret
    elapsed = 0.0
    pane = "❯ "
    enters = 0
    pending_checks = 0

    def pending_prompt(*args: object) -> bool:
        nonlocal pending_checks
        pending_checks += 1
        return pending_checks == (1 if scenario == "pending_before_paste" else 2)

    def broken_observation(*args: object, **kwargs: object) -> None:
        raise RuntimeError(secret)

    def sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    def ready(*args: object, **kwargs: object) -> None:
        sleep(0.02)
        if scenario == "startup_error":
            raise RuntimeError(secret)
        if scenario == "cancelled":
            raise bridge.ClaudeInjectionCancelled(secret)

    def run_tmux(socket: str, *args: str) -> None:
        nonlocal pane, enters
        assert not any(
            getattr(record, "event_name", "").startswith("claude_native_")
            for record in caplog.records
        )
        if args[-1] == "Space":
            pane = "──────\n❯ \n──────\n"
        elif args[0] == "send-keys" and "-l" in args:
            pane = "❯ "
        if args[0] == "paste-buffer":
            if scenario == "transport_error":
                raise RuntimeError(secret)
            pane = "❯ " + content
        if args[-1] == "Enter":
            enters += 1
            if scenario in {"blank_line", "timeout"} or (scenario == "retry" and enters == 1):
                return
            pane = {"empty_capture": "", "missing_glyph": "terminal output"}.get(scenario, "❯ ")

    monkeypatch.setattr(
        bridge,
        "time",
        SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep, time=lambda: elapsed),
    )
    monkeypatch.setattr(delivery_diagnostics, "time", bridge.time)
    monkeypatch.setattr(
        bridge,
        "_wait_for_tmux_info",
        lambda *_a, **_k: {"socket_path": "/unused/socket", "tmux_target": "main"},
    )
    monkeypatch.setattr(bridge, "_restore_occupied_input", lambda *_a, **_k: None)
    monkeypatch.setattr(bridge, "_wait_for_claude_prompt_ready", ready)
    monkeypatch.setattr(bridge, "_run_tmux", run_tmux)
    monkeypatch.setattr(bridge, "_capture_pane", lambda *_a, **_k: pane)
    if scenario == "observation_error":
        monkeypatch.setattr(delivery_diagnostics, "_draft_observation", broken_observation)
    if scenario.startswith("pending_"):
        monkeypatch.setattr(bridge, "has_pending_user_prompt", pending_prompt)
    if scenario == "unknown_command":
        monkeypatch.setattr(bridge, "_unknown_command_rejection_appeared", lambda *_a, **_k: True)
    monkeypatch.setattr(bridge, "_PASTE_COMMIT_TIMEOUT_S", 0.03)
    monkeypatch.setattr(bridge, "_PASTE_SETTLE_S", 0.0)
    monkeypatch.setattr(bridge, "_CLAUDE_READY_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(bridge, "_SUBMIT_VERIFY_TIMEOUT_S", 0.06)
    monkeypatch.setattr(bridge, "_SUBMIT_RETRY_INTERVAL_S", 0.02)

    if scenario == "session_fallback":
        (tmp_path / bridge._CONFIG_FILE).write_text(
            json.dumps({"active_session_id": "bridge-session"})
        )

    with (
        caplog.at_level("INFO", logger=delivery_diagnostics.__name__),
        current_session_id_scope(None if scenario == "session_fallback" else "child-session"),
        input_delivery_scope(
            {
                "input_stable_id": "a" * 32,
                "pending_id": "pending_" + "b" * 32,
                "delivery_attempt_id": "c" * 32,
                "input_enqueued_at_ms": 12345,
            },
            response_id="resp_delivery",
        ),
    ):
        if outcome == "returned":
            bridge.inject_user_message(tmp_path, content=content)
        else:
            expected = bridge.ClaudeInjectionCancelled if scenario == "cancelled" else RuntimeError
            if scenario.startswith("pending_"):
                expected = bridge.ClaudeUserPromptPending
            match = "capture is unavailable" if scenario == "empty_capture" else None
            with pytest.raises(expected, match=match):
                bridge.inject_user_message(tmp_path, content=content)

    records = [
        r for r in caplog.records if getattr(r, "event_name", "").startswith("claude_native_")
    ]
    assert len(records) == 1
    record = records[0]
    assert record.event_name == "claude_native_delivery_finished"
    attrs = record.attributes
    assert attrs["verification"] == verification
    assert attrs["outcome"] == outcome
    assert attrs["input_stable_id"] == "a" * 32
    assert attrs["pending_id"] == "pending_" + "b" * 32
    assert attrs["delivery_attempt_id"] == "c" * 32
    assert attrs["input_enqueued_at_ms"] == 12345
    assert attrs["response_id"] == "resp_delivery"
    assert attrs["delivery_outcome"] == (
        "draft_cleared" if outcome == "returned" and verification == "draft_absent" else "unknown"
    )
    assert record.levelname == (
        "INFO" if verification == "draft_absent" and outcome == "returned" else "WARNING"
    )
    expected_session = "bridge-session" if scenario == "session_fallback" else "child-session"
    assert record.session_id == expected_session
    assert delivery_diagnostics._prompt_delivery_trace.get() is None
    row = record_to_row(record, "harness")
    assert secret not in json.dumps(row)
    assert secret not in record.getMessage()
    assert row["attributes"]["verification"] == verification
    assert attrs["stage_waiting_for_prompt_ms"] == 20

    if scenario == "observation_error":
        assert enters == 1
        assert pane == "❯ "
        assert attrs["submit_sent"] is True
    if scenario == "unknown_command":
        assert enters == 2
        assert attrs["attempt"] == 2
        attempts = json.loads(row["attributes"]["attempts"])
        assert len(attempts) == 2
        assert all(attempt["submit_sent"] for attempt in attempts)
        assert all(attempt["verification"] == "draft_absent" for attempt in attempts)

    assert attrs["content_leading_char"] == (
        "slash" if scenario == "unknown_command" else "letter"
    )
    assert attrs["content_word_count"] == len(secret.split())
    assert attrs["content_non_ascii"] is False
    assert "claude_code_version" not in attrs

    if scenario in {"normal", "empty_capture"}:
        assert attrs["draft_queued_placeholder_visible"] is False
        assert attrs["draft_prompt_row_framed"] is False
        assert attrs["draft_polls"] == 1
        assert attrs["draft_empty_captures"] == 0
        assert attrs["draft_wait_ms"] == 0
        assert attrs["draft_pane_rows"] == 1
        assert attrs["draft_pane_max_columns"] == len("❯ " + secret)
        assert attrs["submit_polls"] == (6 if scenario == "empty_capture" else 1)
        assert attrs["submit_wait_ms"] == (60 if scenario == "empty_capture" else 10)
        assert attrs["submit_pane_rows"] == (0 if scenario == "empty_capture" else 1)
        assert attrs["submit_pane_max_columns"] == (0 if scenario == "empty_capture" else 2)
        assert attrs["submit_capture_empty"] == (scenario == "empty_capture")
        assert attrs["stage_verifying_submit_ms"] == (60 if scenario == "empty_capture" else 10)
        assert attrs["elapsed_ms"] == (80 if scenario == "empty_capture" else 30)
        if scenario == "empty_capture":
            assert attrs["submit_sent"] is True
            assert attrs["error_type"] == "RuntimeError"
            assert enters == 1

    if scenario == "blank_line":
        assert attrs["draft_seen"] is False
        assert attrs["draft_needle_visible_below_prompt"] is True
        assert attrs["leading_blank_line"] is True
        assert attrs["submit_sent"] is True
        assert enters == 1
        assert pane == "❯ \n" + secret
    elif scenario in {"normal", "retry", "timeout", "empty_capture", "missing_glyph"}:
        assert attrs["retries"] == enters - 1
        if scenario == "retry":
            assert enters == 2
    if scenario in {"startup_error", "cancelled"}:
        assert attrs["stage"] == "waiting_for_prompt"
    elif scenario == "transport_error":
        assert attrs["stage"] == "pasting"
    elif scenario.startswith("pending_"):
        assert attrs["stage"] == "checking_pending_prompt"
        assert attrs["submit_sent"] is False
        assert enters == 0


@pytest.mark.parametrize("delivery_fails", [False, True])
def test_summary_logging_failure_preserves_delivery_outcome(
    delivery_fails: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_calls = 0

    def broken_log(*args: object, **kwargs: object) -> None:
        nonlocal log_calls
        log_calls += 1
        raise OSError("log destination unavailable")

    @delivery_diagnostics.trace_delivery(
        session_id_reader=bridge.read_active_session_id,
        cancelled_error=bridge.ClaudeInjectionCancelled,
    )
    def deliver(bridge_dir: Path, *, content: str) -> str:
        if delivery_fails:
            raise RuntimeError("delivery failed")
        return "delivered"

    monkeypatch.setattr(delivery_diagnostics._logger, "log", broken_log)
    with caplog.at_level("INFO", logger=delivery_diagnostics.__name__):
        if delivery_fails:
            with pytest.raises(RuntimeError, match="delivery failed"):
                deliver(tmp_path, content="test prompt")
        else:
            assert deliver(tmp_path, content="test prompt") == "delivered"
    assert log_calls == 1
    assert delivery_diagnostics._prompt_delivery_trace.get() is None


@pytest.mark.parametrize("delivery_fails", [False, True])
def test_trace_setup_failure_preserves_delivery_outcome(
    delivery_fails: bool, tmp_path: Path
) -> None:
    delivered = False

    def unreadable_session(bridge_dir: Path) -> str | None:
        raise PermissionError("diagnostic session lookup failed")

    @delivery_diagnostics.trace_delivery(
        session_id_reader=unreadable_session,
        cancelled_error=bridge.ClaudeInjectionCancelled,
    )
    def deliver(bridge_dir: Path, *, content: str) -> str:
        nonlocal delivered
        delivered = True
        if delivery_fails:
            raise RuntimeError("delivery failed")
        return "delivered"

    with current_session_id_scope(None):
        if delivery_fails:
            with pytest.raises(RuntimeError, match="delivery failed"):
                deliver(tmp_path, content="test prompt")
        else:
            assert deliver(tmp_path, content="test prompt") == "delivered"
    assert delivered
    assert delivery_diagnostics._prompt_delivery_trace.get() is None


@pytest.mark.parametrize("failure", ["exit", "timeout", "os_error"])
@pytest.mark.parametrize("operation", ["send-keys", "private-operation"])
def test_tmux_failure_diagnostics_are_content_free(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
    operation: str,
) -> None:
    private = "private argument and stderr sentinel"

    def run(*_args: object, **_kwargs: object) -> SimpleNamespace:
        if failure == "timeout":
            raise subprocess.TimeoutExpired(private, 10)
        if failure == "os_error":
            raise FileNotFoundError(2, private, private)
        return SimpleNamespace(returncode=1, stderr=private, stdout="")

    monkeypatch.setattr("subprocess.run", run)

    @delivery_diagnostics.trace_delivery(
        session_id_reader=lambda _: "owned-session",
        cancelled_error=bridge.ClaudeInjectionCancelled,
    )
    def deliver(bridge_dir: Path, *, content: str) -> None:
        bridge._run_tmux(private, operation, private)

    with caplog.at_level("WARNING", logger=delivery_diagnostics.__name__):
        with pytest.raises((RuntimeError, FileNotFoundError)):
            deliver(tmp_path, content=private)
    [record] = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "claude_native_delivery_finished"
    ]
    row = record_to_row(record, source="runner")
    attrs = row["attributes"]
    assert attrs["tmux_operation"] == ("send-keys" if operation == "send-keys" else "other")
    assert attrs["outcome"] == "error"
    assert private not in json.dumps(row)
    key, value = {
        "exit": ("tmux_returncode", "1"),
        "timeout": ("tmux_timeout_s", "10.0"),
        "os_error": ("tmux_os_errno", "2"),
    }[failure]
    assert attrs[key] == value


def test_tmux_cleanup_failure_preserves_first_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    failures = iter(
        [
            SimpleNamespace(returncode=1, stderr="delivery failed", stdout=""),
            SimpleNamespace(returncode=2, stderr="cleanup failed", stdout=""),
        ]
    )
    monkeypatch.setattr("subprocess.run", lambda *args, **kwargs: next(failures))

    @delivery_diagnostics.trace_delivery(
        session_id_reader=lambda _: None, cancelled_error=bridge.ClaudeInjectionCancelled
    )
    def deliver(bridge_dir: Path, *, content: str) -> None:
        try:
            bridge._run_tmux("owned-socket", "paste-buffer")
        finally:
            with contextlib.suppress(RuntimeError):
                bridge._run_tmux("owned-socket", "kill-session")

    with caplog.at_level("WARNING", logger=delivery_diagnostics.__name__):
        with pytest.raises(RuntimeError, match="delivery failed"):
            deliver(tmp_path, content="prompt")
    [record] = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "claude_native_delivery_finished"
    ]
    attrs = record_to_row(record, source="runner")["attributes"]
    assert attrs["tmux_operation"] == "paste-buffer"
    assert attrs["tmux_returncode"] == "1"


_RULE = "─" * 40


@pytest.mark.parametrize(
    ("content", "leading"),
    [
        ("fix the bug", "letter"),
        ("42 more", "digit"),
        ("/review now", "slash"),
        ("!git status", "bang"),
        ("@notes.md", "at"),
        ("# remember", "hash"),
        ("? keys", "question"),
        ("\u00e9t\u00e9", "non_ascii"),
        ("- item", "other"),
        ("  \n ", "none"),
    ],
)
def test_content_shape_names_only_the_leading_character_class(content: str, leading: str) -> None:
    shape = delivery_diagnostics._content_shape(content)
    assert shape["content_leading_char"] == leading
    assert shape["content_word_count"] == len(content.split())
    assert shape["content_non_ascii"] is (not content.isascii())


def test_delivery_summary_reports_a_queued_submit_and_the_claude_version(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A message Claude queued behind a busy turn, and the build that queued it, are visible."""
    (tmp_path / "context.json").write_text(
        json.dumps({"context_window_size": 200000, "claude_code_version": "2.1.299"})
    )
    private = "!d\u00e9j\u00e0 vu again"
    queued_pane = (
        f"{_RULE}\n\u276f\u00a0Press up to edit queued messages\n{_RULE}\n  esc to interrupt\n"
    )

    @delivery_diagnostics.trace_delivery(
        session_id_reader=lambda _: "owned-session",
        cancelled_error=bridge.ClaudeInjectionCancelled,
    )
    def deliver(bridge_dir: Path, *, content: str) -> None:
        delivery_diagnostics.start_attempt()
        delivery_diagnostics.record_verification(
            draft_still_present=False,
            pane=queued_pane,
            needle=content,
            prompt_glyph="\u276f",
            start=0.0,
            retries=0,
            polls=1,
        )

    with caplog.at_level("INFO", logger=delivery_diagnostics.__name__):
        deliver(tmp_path, content=private)
    [record] = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "claude_native_delivery_finished"
    ]
    attrs = record.attributes
    assert attrs["submit_queued_placeholder_visible"] is True
    assert attrs["submit_prompt_row_framed"] is True
    assert attrs["claude_code_version"] == "2.1.299"
    assert attrs["content_leading_char"] == "bang"
    assert attrs["content_word_count"] == 3
    assert attrs["content_non_ascii"] is True
    assert "vu again" not in json.dumps(record_to_row(record, "harness"))


@pytest.mark.parametrize("context", [None, "not json", '["a list"]', '{"claude_code_version": 7}'])
def test_unreadable_status_snapshot_omits_the_claude_version(
    context: str | None, tmp_path: Path
) -> None:
    if context is not None:
        (tmp_path / "context.json").write_text(context)
    assert delivery_diagnostics._claude_code_version(tmp_path) == {}


@pytest.mark.parametrize(
    ("pane", "expected", "frame_geometry"),
    [
        (
            "scrollback\n──────\n❯ private draft\n  private second row\n──────\n  footer\n",
            {
                "composer_box_rows": "2",
                "composer_box_framed": "True",
                "composer_box_blank_rows": "0",
                "composer_first_row_glyph_only": "False",
                "composer_pane_rows": "6",
                "composer_pane_max_columns": "20",
                "composer_rule_rows": "2",
            },
            {
                "composer_frame_rule_rows": "2",
                "composer_frame_first_rule_row": "1",
                "composer_frame_last_rule_row": "4",
                "composer_previous_rule_row": "1",
                "composer_previous_rule_indent": "0",
                "composer_last_rule_row": "4",
                "composer_last_rule_indent": "0",
            },
        ),
        (
            "scrollback\n──────\n❯\n",
            {
                "composer_box_rows": "1",
                "composer_box_framed": "False",
                "composer_box_blank_rows": "0",
                "composer_first_row_glyph_only": "True",
                "composer_pane_rows": "3",
                "composer_pane_max_columns": "10",
                "composer_rule_rows": "1",
            },
            {
                "composer_frame_rule_rows": "1",
                "composer_frame_first_rule_row": "1",
                "composer_frame_last_rule_row": "1",
                "composer_last_rule_row": "1",
                "composer_last_rule_indent": "0",
            },
        ),
        (
            "  ──────\n  ❯ private older\n──────\n❯ private draft\n  private continuation\n",
            {
                "composer_box_rows": "2",
                "composer_box_framed": "False",
                "composer_box_blank_rows": "0",
                "composer_first_row_glyph_only": "False",
                "composer_pane_rows": "5",
                "composer_pane_max_columns": "22",
                "composer_rule_rows": "2",
            },
            {
                "composer_frame_rule_rows": "1",
                "composer_frame_first_rule_row": "2",
                "composer_frame_last_rule_row": "2",
                "composer_previous_rule_row": "0",
                "composer_previous_rule_indent": "2",
                "composer_last_rule_row": "2",
                "composer_last_rule_indent": "0",
            },
        ),
        (
            "──────\n❯ private older\n──────\n❯ private draft\n  private continuation\n",
            {
                "composer_box_rows": "2",
                "composer_box_framed": "False",
                "composer_box_blank_rows": "0",
                "composer_first_row_glyph_only": "False",
                "composer_pane_rows": "5",
                "composer_pane_max_columns": "22",
                "composer_rule_rows": "2",
            },
            {
                "composer_frame_rule_rows": "1",
                "composer_frame_first_rule_row": "2",
                "composer_frame_last_rule_row": "2",
                "composer_previous_rule_row": "0",
                "composer_previous_rule_indent": "0",
                "composer_last_rule_row": "2",
                "composer_last_rule_indent": "0",
            },
        ),
    ],
    ids=["two-row-draft", "clipped-glyph-row", "different-indents", "newer-opening-rule"],
)
@pytest.mark.parametrize("geometry_failure", [False, True], ids=["geometry", "broken-geometry"])
def test_an_uncleared_composer_logs_its_shape_without_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    pane: str,
    expected: dict[str, str],
    frame_geometry: dict[str, str],
    geometry_failure: bool,
) -> None:
    """A refused clear records the box's shape, so the failing layout can be named later."""
    monkeypatch.setattr(bridge, "_capture_pane", lambda *_args, **_kwargs: pane)
    monkeypatch.setattr(bridge, "_run_tmux", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bridge.time, "sleep", lambda _s: None)
    observation_calls = 0

    def broken_geometry(_pane: str) -> dict[str, int]:
        nonlocal observation_calls
        observation_calls += 1
        raise RuntimeError("private geometry error")

    if geometry_failure:
        monkeypatch.setattr(bridge, "_composer_frame_geometry", broken_geometry, raising=False)

    @delivery_diagnostics.trace_delivery(
        session_id_reader=lambda _: "owned-session",
        cancelled_error=bridge.ClaudeInjectionCancelled,
    )
    def deliver(bridge_dir: Path, *, content: str) -> None:
        delivery_diagnostics.start_attempt()
        bridge._clear_composer("/tmp/sock", "main", bridge_dir=bridge_dir)

    with caplog.at_level("INFO", logger=delivery_diagnostics.__name__):
        with pytest.raises(bridge.ClaudeComposerNotCleared):
            deliver(tmp_path, content="hello")
    [record] = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "claude_native_delivery_finished"
    ]
    row = record_to_row(record, source="runner")
    attrs = row["attributes"]
    assert {key: attrs[key] for key in expected} == expected
    assert attrs["composer_box_found"] == "True"
    assert attrs["composer_capture_empty"] == "False"
    assert attrs["error_type"] == "ClaudeComposerNotCleared"
    if geometry_failure:
        assert observation_calls == 1
        assert "composer_frame_rule_rows" not in attrs
    else:
        assert {key: attrs[key] for key in frame_geometry} == frame_geometry
        if "composer_previous_rule_row" not in frame_geometry:
            assert "composer_previous_rule_row" not in attrs
    assert "private" not in json.dumps(row)


@pytest.mark.parametrize("stage", ["waiting_for_prompt", "waiting_for_composer"])
@pytest.mark.parametrize("capture_state", ["nonempty", "last-empty", "empty"])
def test_readiness_timeout_records_content_free_geometry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stage: str,
    capture_state: str,
) -> None:
    private = "private readiness input and path"
    pane = (
        f"{_RULE}\n! {private}\n"
        + "\n".join(f"  output row {number}" for number in range(24))
        + f"\n{_RULE}\n  footer\n"
    )
    observed = "" if capture_state == "empty" else pane
    captures = iter([observed, observed if capture_state == "nonempty" else ""])
    elapsed = 0.0

    def sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    clock = SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep, time=lambda: elapsed)
    monkeypatch.setattr(bridge, "time", clock)
    monkeypatch.setattr(delivery_diagnostics, "time", clock)
    monkeypatch.setattr(bridge, "_CLAUDE_READY_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(bridge, "_capture_pane", lambda *_: next(captures))
    monkeypatch.setattr(bridge, "_claude_pane_state", lambda *_: bridge._ClaudePaneState(True))

    @delivery_diagnostics.trace_delivery(
        session_id_reader=lambda _: None,
        cancelled_error=bridge.ClaudeInjectionCancelled,
    )
    def deliver(bridge_dir: Path, *, content: str) -> None:
        delivery_diagnostics.set_stage(stage)
        if stage == "waiting_for_composer":
            delivery_diagnostics.start_attempt()
        bridge._wait_for_claude_prompt_ready(
            str(bridge_dir), "main", timeout_s=0.01, extend_for_slow_boot=False
        )

    with caplog.at_level("INFO", logger=delivery_diagnostics.__name__):
        with pytest.raises(bridge.ClaudePromptTimeout) as failure:
            deliver(tmp_path / private, content=private)
    empty_captures = {"nonempty": 0, "last-empty": 1, "empty": 2}[capture_state]
    assert str(failure.value) == (
        "Claude Code terminal did not become ready within 0.0s "
        f"(input prompt never rendered in 2 polls, {empty_captures} empty captures, "
        "0 repaint requests). The message was not delivered."
        + bridge._format_terminal_failure_tail(observed)
    )
    [record] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "claude_native_delivery_finished"
    ]
    row = record_to_row(record, "harness")
    attributes = row["attributes"]
    assert attributes["stage"] == stage
    assert attributes["outcome"] == "error"
    assert attributes["error_type"] == "ClaudePromptTimeout"
    assert attributes["prompt_readiness_pane_rows"] == str(len(observed.splitlines()))
    assert attributes["prompt_readiness_pane_max_columns"] == ("0" if not observed else "40")
    assert attributes["prompt_readiness_capture_empty"] == str(not observed)
    assert attributes["prompt_readiness_last_capture_empty"] == str(capture_state != "nonempty")
    assert attributes["prompt_readiness_snapshot_source"] == "last_nonempty"
    assert attributes["prompt_readiness_box_found"] == str(bool(observed))
    assert attributes["prompt_readiness_box_framed"] == str(bool(observed))
    assert attributes["prompt_readiness_box_rows"] == ("25" if observed else "0")
    assert attributes["prompt_readiness_prompt_glyph_visible"] == "False"
    assert attributes["prompt_readiness_prompt_row_framed"] == "False"
    assert private not in json.dumps(row) + record.getMessage()
    assert "output row" not in json.dumps(row)
    assert {"pane", "box_reader", "prompt_glyph"}.isdisjoint(attributes)
    assert delivery_diagnostics._prompt_delivery_trace.get() is None
    assert elapsed == pytest.approx(0.01)


def test_readiness_geometry_failure_does_not_replace_delivery_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def broken_reader(pane: str) -> tuple[list[str], bool] | None:
        raise ValueError("private diagnostic error")

    @delivery_diagnostics.trace_delivery(
        session_id_reader=lambda _: None,
        cancelled_error=bridge.ClaudeInjectionCancelled,
    )
    def deliver(bridge_dir: Path, *, content: str) -> None:
        delivery_diagnostics.record_readiness(
            pane="private pane", prompt_glyph="❯", box_reader=broken_reader
        )
        raise bridge.ClaudePromptTimeout("original timeout")

    with caplog.at_level("INFO", logger=delivery_diagnostics.__name__):
        with pytest.raises(bridge.ClaudePromptTimeout, match="original timeout"):
            deliver(tmp_path, content="test prompt")
    [record] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "claude_native_delivery_finished"
    ]
    attributes = record_to_row(record, "harness")["attributes"]
    assert attributes["error_type"] == "ClaudePromptTimeout"
    assert "prompt_readiness_box_found" not in attributes
    assert "private" not in caplog.text
