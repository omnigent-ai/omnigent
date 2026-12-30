"""Tests for the native Antigravity (agy) executor bridge (web-turn injection).

These pin the write path: a web/mobile turn is delivered to the running agy by
TYPING IT INTO the agy TUI pane over tmux (``inject_user_message_via_tui``,
mocked here), which agy records as a real ``USER_INPUT`` step on the cascade the
TUI displays; agy's reply is mirrored back by the read driver — so the executor
yields a ``TurnComplete`` with no text rather than fabricating a reply. Typing
into the TUI (not headless ``SendUserCascadeMessage`` RPC) is what unifies the
agy TUI and the web mirror onto ONE cascade, giving claude/codex-native parity
(#1156/#1158). Here the inject is stubbed so the tests assert the executor's
wiring — what text it delivers and how it maps success/failure to events.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

import omnigent.inner.antigravity_native_executor as executor_mod
from omnigent.harnesses.antigravity_native import reader as reader_mod
from omnigent.harnesses.antigravity_native.bridge import (
    AgyExistingDraftError,
    AgyMessageNotSentError,
    AntigravityNativeBridgeState,
    record_completed_agy_turn,
    write_bridge_state,
    write_tmux_target,
)
from omnigent.inner.antigravity_native_executor import AntigravityNativeExecutor
from omnigent.inner.executor import (
    ExecutorError,
    ExecutorEvent,
    InjectionDeliveryAmbiguous,
    InterruptOutcome,
    TurnCancelled,
    TurnComplete,
)
from omnigent.inner.native_attachments import attachment_cache_dir
from omnigent.runtime.harnesses import _scaffold
from tests._helpers.polling import poll_until_async
from tests.budgets import budget

_CONVERSATION_ID = "90468e33-38c3-4e48-ae9f-03c843196227"
_NEXT_CASCADE_ID = "5d9a5a0e-00ad-4bd3-97f1-f09ddb08635b"
_PLACEHOLDER_ID = "agy_conv_placeholder123"
_PORT = 52548
_ECHOED_MODEL = "MODEL_PLACEHOLDER_M20"
_RECOMMENDED_MODEL = "MODEL_PLACEHOLDER_M132"


def _executor(tmp_path: Path) -> AntigravityNativeExecutor:
    """
    Build an executor with an explicit bridge dir (no env needed).

    :param tmp_path: Pytest temporary directory used as the bridge dir.
    :returns: A configured :class:`AntigravityNativeExecutor`.
    """
    return AntigravityNativeExecutor(bridge_dir=tmp_path)


def _seed_state(tmp_path: Path, *, conversation_id: str = _CONVERSATION_ID) -> None:
    """
    Write bridge state the executor will read before delivering.

    :param tmp_path: Bridge directory.
    :param conversation_id: agy conversation id to record (a real id, or an
        ``agy_conv_*`` placeholder to model a fresh, not-yet-discovered session).
    :returns: None.
    """
    write_bridge_state(
        tmp_path,
        AntigravityNativeBridgeState(session_id="conv_test", conversation_id=conversation_id),
    )


def _steps_with_model(model: str) -> list[dict[str, object]]:
    """
    Build a trajectory-step list whose latest USER_INPUT step carries ``model``.

    Mirrors the live wire shape the executor reads to echo agy's current model:
    ``step.userInput.userConfig.plannerConfig.planModel`` (a string) on a
    ``CORTEX_STEP_TYPE_USER_INPUT`` step. Includes a trailing non-USER_INPUT
    step so the test exercises "find the latest USER_INPUT", not "take the last".

    :param model: agy model enum string to embed in the latest USER_INPUT step.
    :returns: A step list ending past the USER_INPUT step.
    """
    return [
        {
            "stepIndex": 0,
            "type": "CORTEX_STEP_TYPE_USER_INPUT",
            "userInput": {"userConfig": {"plannerConfig": {"planModel": "MODEL_PLACEHOLDER_OLD"}}},
        },
        {
            "stepIndex": 1,
            "type": "CORTEX_STEP_TYPE_USER_INPUT",
            "userInput": {"userConfig": {"plannerConfig": {"planModel": model}}},
        },
        {"stepIndex": 2, "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE", "plannerResponse": {}},
    ]


# When delivery begins typing each turn; agy's input times sit 1 ms either side of it.
_TYPED_AT = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
_STALE_INPUT_AT = (_TYPED_AT - timedelta(milliseconds=1)).isoformat().replace("+00:00", "Z")
_FRESH_INPUT_AT = (_TYPED_AT + timedelta(milliseconds=1)).isoformat().replace("+00:00", "Z")


class _FrozenDatetime(datetime):
    """``datetime`` whose ``now`` is :data:`_TYPED_AT`."""

    @classmethod
    def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
        return _TYPED_AT


def _summary(status: str, user_input_at: str = _FRESH_INPUT_AT) -> dict[str, object]:
    """
    Build agy's cascade summary as ``GetAllCascadeTrajectories`` reports it.

    :param status: Run status suffix, e.g. ``"RUNNING"`` or ``"IDLE"``.
    :param user_input_at: The summary's ``lastUserInputTime``; by default agy has
        recorded the delivered message.
    :returns: One ``trajectorySummaries`` entry.
    """
    return {
        "status": f"CASCADE_RUN_STATUS_{status}",
        "lastUserInputTime": user_input_at,
        "trajectoryType": "CORTEX_TRAJECTORY_TYPE_CASCADE",
    }


def _turn_step(kind: str, status: str = "DONE", **fields: object) -> dict[str, object]:
    """
    Build one cascade step as ``GetCascadeTrajectorySteps`` reports it.

    :param kind: Step type suffix, e.g. ``"USER_INPUT"`` or ``"PLANNER_RESPONSE"``.
    :param status: Step status suffix, e.g. ``"DONE"`` or ``"ERROR"``.
    :param fields: Extra step fields, e.g. ``plannerResponse``.
    :returns: One step dict.
    """
    return {
        "type": f"CORTEX_STEP_TYPE_{kind}",
        "status": f"CORTEX_STEP_STATUS_{status}",
        **fields,
    }


@dataclass
class _AgyStatusScript:
    """
    agy's scripted run status for the post-delivery turn wait.

    :param entries: One per status read: the session cascade's summary, or an
        exception the RPC raises. The last entry repeats.
    :param reads: How many status reads the executor made.
    :param alive: What the agy terminal liveness check reports.
    :param screens: One per pane read: whether agy's screen shows a running turn,
        or ``None`` when it cannot be read. The last entry repeats.
    :param screen_reads: How many pane reads the executor made.
    :param before_read: Called with each read's index before it is answered.
    :param cascade_id: Key used for the current cascade in trajectory summaries.
    :param other_summaries: Other trajectories returned by agy.
    :param steps: The cascade's steps, or an exception their RPC raises; by default
        the delivered input and the model's finished reply.
    :param step_reads: The cascades whose steps the executor read.
    """

    entries: list[dict[str, object] | Exception] = field(
        default_factory=lambda: [_summary("RUNNING"), _summary("IDLE")]
    )
    reads: int = 0
    alive: bool = True
    screens: list[bool | None] = field(default_factory=lambda: [None])
    screen_reads: int = 0
    before_read: Callable[[int], None] | None = None
    cascade_id: str = _CONVERSATION_ID
    other_summaries: dict[str, dict[str, object]] = field(default_factory=dict)
    steps: list[dict[str, object]] | Exception = field(
        default_factory=lambda: [_turn_step("USER_INPUT"), _turn_step("PLANNER_RESPONSE")]
    )
    step_reads: list[str] = field(default_factory=list)
    read_timeouts: list[float | None] = field(default_factory=list)


@pytest.fixture
def agy_status(monkeypatch: pytest.MonkeyPatch) -> _AgyStatusScript:
    """
    Script agy's run status over connect-RPC, by default a turn agy ran and finished.

    :param monkeypatch: pytest monkeypatch fixture.
    :returns: The script; tests replace ``entries`` before driving a turn.
    """
    script = _AgyStatusScript()

    def _summaries(port: int, *, timeout_s: float | None = None) -> dict[str, object]:
        script.read_timeouts.append(timeout_s)
        assert port == _PORT
        if script.before_read is not None:
            script.before_read(script.reads)
        entry = script.entries[min(script.reads, len(script.entries) - 1)]
        script.reads += 1
        if isinstance(entry, Exception):
            raise entry
        summaries = dict(script.other_summaries)
        summaries[script.cascade_id] = entry
        return {"trajectorySummaries": summaries}

    monkeypatch.setattr(
        executor_mod,
        "resolve_language_server_port",
        lambda conversation_id, **_kw: _PORT if conversation_id == _CONVERSATION_ID else None,
    )
    monkeypatch.setattr(executor_mod, "get_all_cascade_trajectories", _summaries)

    def _steps(port: int, cascade_id: str) -> list[dict[str, object]]:
        assert port == _PORT
        script.step_reads.append(cascade_id)
        if isinstance(script.steps, Exception):
            raise script.steps
        return script.steps

    monkeypatch.setattr(executor_mod, "get_trajectory_steps", _steps)
    monkeypatch.setattr(executor_mod, "agy_terminal_alive", lambda _bridge_dir: script.alive)

    def _turn_on_screen(_bridge_dir: Path) -> bool | None:
        screen = script.screens[min(script.screen_reads, len(script.screens) - 1)]
        script.screen_reads += 1
        return screen

    monkeypatch.setattr(executor_mod, "agy_turn_on_screen", _turn_on_screen)
    monkeypatch.setattr(executor_mod, "datetime", _FrozenDatetime)
    monkeypatch.setattr(executor_mod, "_TURN_POLL_INTERVAL_S", 0.0)
    return script


@pytest.fixture
def injected(monkeypatch: pytest.MonkeyPatch, agy_status: _AgyStatusScript) -> dict[str, object]:
    """
    Stub the agy TUI inject, recording each turn the executor delivers.

    The write path types the turn into the agy TUI pane via
    ``inject_user_message_via_tui``; this records every ``{bridge_dir, content}``
    call and, when ``rec["raise"]`` is set, raises it (modeling a dead/unavailable
    TUI pane).

    :param monkeypatch: pytest monkeypatch fixture.
    :param agy_status: agy's scripted run status, so each delivered turn finishes.
    :returns: A mutable dict: ``calls`` (recorded injects) + ``raise`` (optional).
    """
    del agy_status
    rec: dict[str, object] = {"calls": [], "raise": None}

    def _inject(bridge_dir: Path, *, content: str, **_kw: object) -> None:
        calls = rec["calls"]
        assert isinstance(calls, list)
        calls.append({"bridge_dir": bridge_dir, "content": content})
        exc = rec["raise"]
        if exc is not None:
            assert isinstance(exc, BaseException)
            raise exc

    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    return rec


def _injected(rec: dict[str, object]) -> list[dict[str, object]]:
    """Return the recorded TUI inject calls, in order."""
    calls = rec["calls"]
    assert isinstance(calls, list)
    return calls


async def _run(executor: AntigravityNativeExecutor, text: str) -> list[ExecutorEvent]:
    """
    Drive ``run_turn`` with a single user message and collect its events.

    :param executor: Executor under test.
    :param text: User message text.
    :returns: The yielded executor events.
    """
    return [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": text}],
            tools=[],
            system_prompt="",
        )
    ]


# ---------------------------------------------------------------------------
# capability flags
# ---------------------------------------------------------------------------


def test_does_not_support_streaming(tmp_path: Path) -> None:
    """
    ``supports_streaming`` is ``False``.

    Assistant output is posted by the read driver, not streamed by the executor,
    so it must report no streaming or the workflow would await chunks that never
    come.
    """
    assert _executor(tmp_path).supports_streaming() is False


def test_supports_live_message_queue(tmp_path: Path) -> None:
    """
    ``supports_live_message_queue`` is ``True``.

    The server routes mid-turn web messages to ``enqueue_session_message``; the
    executor advertises live steering so that wiring stays active under the RPC
    turn-send path.
    """
    assert _executor(tmp_path).supports_live_message_queue() is True


# ---------------------------------------------------------------------------
# run_turn — delivery (TUI injection)
# ---------------------------------------------------------------------------


def test_run_turn_delivers_via_tui_and_completes(
    tmp_path: Path, injected: dict[str, object]
) -> None:
    """
    ``run_turn`` types the user text into the agy TUI and yields a text-less TurnComplete.

    The turn is injected into the TUI pane (#1156/#1158) — agy records it as a
    real USER_INPUT on the cascade the TUI displays and the read driver mirrors
    the reply, so the executor yields ``TurnComplete`` with ``response=None``
    (fabricating text here would duplicate the mirrored reply).
    """
    _seed_state(tmp_path)
    events = asyncio.run(_run(_executor(tmp_path), "what is 2+2?"))
    calls = _injected(injected)
    assert len(calls) == 1
    assert calls[0]["content"] == "what is 2+2?"
    assert calls[0]["bridge_dir"] == tmp_path
    assert len(events) == 1
    assert isinstance(events[0], TurnComplete)
    assert events[0].response is None


def test_run_turn_flattens_content_blocks(tmp_path: Path, injected: dict[str, object]) -> None:
    """Content-block user messages are flattened to text before injection."""
    _seed_state(tmp_path)

    async def _drive() -> list[ExecutorEvent]:
        return [
            event
            async for event in _executor(tmp_path).run_turn(
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "line one"},
                            # malformed data URI (no comma) -> not materialized
                            {"type": "input_image", "image_url": "data:image/png;base64"},
                            {"type": "input_text", "text": "line two"},
                        ],
                    }
                ],
                tools=[],
                system_prompt="",
            )
        ]

    events = asyncio.run(_drive())
    # The unmaterializable image contributes a visible marker, not a
    # silent drop; attachment lines precede the text lines.
    assert _injected(injected)[0]["content"] == (
        "[Attachment attachment could not be loaded]\nline one\nline two"
    )
    assert isinstance(events[0], TurnComplete)


def test_run_turn_uses_latest_user_message(tmp_path: Path, injected: dict[str, object]) -> None:
    """Only the latest user message is delivered (history is not replayed)."""
    _seed_state(tmp_path)

    async def _drive() -> list[ExecutorEvent]:
        return [
            event
            async for event in _executor(tmp_path).run_turn(
                messages=[
                    {"role": "user", "content": "old question"},
                    {"role": "assistant", "content": "old answer"},
                    {"role": "user", "content": "new question"},
                ],
                tools=[],
                system_prompt="",
            )
        ]

    asyncio.run(_drive())
    assert _injected(injected)[0]["content"] == "new question"


def test_run_turn_no_user_text_errors(tmp_path: Path, injected: dict[str, object]) -> None:
    """A turn with no user text yields an ExecutorError without injecting."""
    _seed_state(tmp_path)

    async def _drive() -> list[ExecutorEvent]:
        return [
            event
            async for event in _executor(tmp_path).run_turn(
                messages=[{"role": "assistant", "content": "only assistant"}],
                tools=[],
                system_prompt="",
            )
        ]

    events = asyncio.run(_drive())
    assert _injected(injected) == []
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)


# a tiny valid base64 PNG data URI (1x1 pixel), materialized to disk + referenced
_PNG_DATA_URI = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def test_run_turn_image_attachment_materialized(
    tmp_path: Path, injected: dict[str, object]
) -> None:
    """An image block is written to the session cache and referenced by path."""
    _seed_state(tmp_path)

    async def _drive() -> list[ExecutorEvent]:
        return [
            event
            async for event in _executor(tmp_path).run_turn(
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_image", "image_url": _PNG_DATA_URI},
                            {"type": "input_text", "text": "describe this"},
                        ],
                    }
                ],
                tools=[],
                system_prompt="",
            )
        ]

    events = asyncio.run(_drive())
    content = _injected(injected)[0]["content"]
    assert isinstance(content, str)
    # attachment marker is prepended ahead of the typed text
    assert content.startswith("[Attached: ")
    assert str(attachment_cache_dir(tmp_path)) in content
    assert content.endswith("describe this")
    assert isinstance(events[0], TurnComplete)


def test_run_turn_attachment_only_no_longer_errors(
    tmp_path: Path, injected: dict[str, object]
) -> None:
    """An attachment-only turn injects the marker instead of hard-erroring."""
    _seed_state(tmp_path)

    async def _drive() -> list[ExecutorEvent]:
        return [
            event
            async for event in _executor(tmp_path).run_turn(
                messages=[
                    {
                        "role": "user",
                        "content": [{"type": "input_image", "image_url": _PNG_DATA_URI}],
                    }
                ],
                tools=[],
                system_prompt="",
            )
        ]

    events = asyncio.run(_drive())
    content = _injected(injected)[0]["content"]
    assert isinstance(content, str)
    assert content.startswith("[Attached: ")
    assert isinstance(events[0], TurnComplete)
    assert not any(isinstance(event, ExecutorError) for event in events)


# ---------------------------------------------------------------------------
# run_turn — failure mapping
# ---------------------------------------------------------------------------


def test_run_turn_missing_state_errors(tmp_path: Path, injected: dict[str, object]) -> None:
    """With no bridge state, ``run_turn`` yields an undelivered ExecutorError (no inject)."""
    events = asyncio.run(_run(_executor(tmp_path), "hi"))
    assert _injected(injected) == []
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert "bridge state is missing" in events[0].message
    assert events[0].undelivered is True


def test_run_turn_inactive_session_errors(
    tmp_path: Path, injected: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mismatched request session id blocks delivery with an undelivered ExecutorError."""
    _seed_state(tmp_path)
    executor = _executor(tmp_path)
    monkeypatch.setattr(executor, "_request_session_id", "conv_other")
    events = asyncio.run(_run(executor, "hi"))
    assert _injected(injected) == []
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert "no longer active" in events[0].message
    assert events[0].undelivered is True


@pytest.mark.parametrize(
    ("failure", "undelivered"),
    [
        (RuntimeError("agy did not accept the submitted message"), False),
        (AgyMessageNotSentError("agy is asking whether to trust /work/repo"), True),
    ],
    ids=["after-submit", "nothing-submitted"],
)
def test_run_turn_tui_inject_error_surfaces(
    tmp_path: Path, injected: dict[str, object], failure: RuntimeError, undelivered: bool
) -> None:
    """
    A ``RuntimeError`` from the TUI inject surfaces as an ExecutorError.

    The inject raises when the agy pane is gone / never advertised / the submit
    never started a turn; the executor must surface it (so the UI can prompt a
    restart) rather than report a fake success the mirror never fills. Only a
    failure before any submit key says agy never got the message.
    """
    _seed_state(tmp_path)
    injected["raise"] = failure
    events = asyncio.run(_run(_executor(tmp_path), "hi"))
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert "the agy TUI" in events[0].message
    assert events[0].undelivered is undelivered


# ---------------------------------------------------------------------------
# run_turn — waiting for agy to finish the delivered turn
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("entries", "reads_to_finish"),
    [
        # The previous turn's idle summary, then this turn running and finishing.
        ([_summary("IDLE"), _summary("RUNNING"), _summary("IDLE"), _summary("IDLE")], 4),
        # A turn that ran entirely between two reads: idle, with input from this turn.
        ([_summary("IDLE", _FRESH_INPUT_AT)], 2),
    ],
    ids=["ran-then-idle", "finished-between-reads"],
)
def test_run_turn_completes_once_agy_reports_the_turn_finished(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    entries: list[dict[str, object] | Exception],
    reads_to_finish: int,
) -> None:
    """
    The turn completes on agy's own idle status for this turn, not on delivery.

    An idle reading left over from the previous turn is not this turn's end, and
    idle must hold on consecutive reads, like the reader's idle backstop.
    """
    _seed_state(tmp_path)
    agy_status.entries = entries
    events = asyncio.run(_run(_executor(tmp_path), "edit the file"))
    assert len(_injected(injected)) == 1
    assert agy_status.reads == reads_to_finish
    assert len(events) == 1
    assert isinstance(events[0], TurnComplete)
    assert events[0].response is None


def test_run_turn_uses_the_latest_root_cascade_after_a_new_turn(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
) -> None:
    """A later turn may have a cascade id different from bridge conversation state."""
    _seed_state(tmp_path, conversation_id=_CONVERSATION_ID)
    agy_status.cascade_id = _NEXT_CASCADE_ID
    agy_status.other_summaries = {
        _CONVERSATION_ID: _summary("IDLE", _STALE_INPUT_AT),
    }
    agy_status.entries = [
        _summary("RUNNING", _FRESH_INPUT_AT),
        _summary("IDLE", _FRESH_INPUT_AT),
        _summary("IDLE", _FRESH_INPUT_AT),
    ]

    events = asyncio.run(_run(_executor(tmp_path), "second turn"))

    assert agy_status.reads == 3
    assert len(_injected(injected)) == 1
    assert len(events) == 1
    assert isinstance(events[0], TurnComplete)


@pytest.mark.parametrize("started", [True, False], ids=["agy-still-runs", "agy-never-started"])
def test_run_turn_waits_out_a_running_turn_until_its_budget(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
    started: bool,
) -> None:
    """
    A turn agy keeps running, including one parked on a permission prompt, stays open.

    agy reports a cascade RUNNING while a permission prompt waits, so the turn stays
    open until its budget and then fails as unconfirmed.
    """
    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING") if started else _summary("IDLE", _STALE_INPUT_AT)]
    agy_status.screens = [False]
    monkeypatch.setattr(executor_mod, "_TURN_COMPLETION_TIMEOUT_S", 0.0)
    events = asyncio.run(_run(_executor(tmp_path), "run the tests"))
    assert len(_injected(injected)) == 1
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    if started:
        assert "still running" in events[0].message
    else:
        assert "did not start a turn" in events[0].message


@pytest.mark.parametrize(
    ("alive", "expected"),
    [(False, "the agy terminal exited"), (True, "could not be read")],
    ids=["agy-exited", "status-unreadable"],
)
def test_run_turn_fails_when_agy_cannot_be_observed(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
    alive: bool,
    expected: str,
) -> None:
    """
    A turn fails promptly when agy exits mid-turn, or its status stays unreadable.
    """
    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING"), httpx.ConnectError("connection refused")]
    agy_status.alive = alive
    monkeypatch.setattr(executor_mod, "_TURN_UNREADABLE_TIMEOUT_S", 0.0)
    events = asyncio.run(_run(_executor(tmp_path), "edit the file"))
    assert agy_status.reads == 2
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert expected in events[0].message


@pytest.mark.parametrize(
    "reader_closed_cleanly",
    [True, False],
    ids=["reader-recorded-clean-close", "no-clean-close-record"],
)
def test_run_turn_needs_a_clean_close_record_when_agy_exits(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
    reader_closed_cleanly: bool,
) -> None:
    """
    A terminal that exits after one idle read completes the turn only on a clean close.

    The reader records no clean close for a turn that ended in ERROR, so without its
    record the outcome is unknown and the turn fails, keeping the session.
    """
    _seed_state(tmp_path)
    if reader_closed_cleanly:
        record_completed_agy_turn(
            tmp_path, cascade_id=_CONVERSATION_ID, last_user_input_time=_FRESH_INPUT_AT
        )
    agy_status.entries = [
        _summary("RUNNING"),
        _summary("IDLE"),
        httpx.ConnectError("connection refused"),
    ]
    agy_status.alive = False
    monkeypatch.setattr(executor_mod, "_TURN_POLL_INTERVAL_S", 0.0)

    events = asyncio.run(_run(_executor(tmp_path), "edit the file"))

    assert agy_status.reads == 3
    assert len(_injected(injected)) == 1
    assert len(events) == 1
    if reader_closed_cleanly:
        assert isinstance(events[0], TurnComplete)
    else:
        assert isinstance(events[0], ExecutorError)
        assert "terminal exited before" in events[0].message
        assert events[0].preserve_session is True


@pytest.mark.parametrize(
    ("status_available", "planner_error"),
    [(False, False), (True, False), (True, True)],
    ids=["status-lost", "verified-clean", "verified-error"],
)
def test_idle_backstop_does_not_confirm_an_unverified_outcome(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
    status_available: bool,
    planner_error: bool,
) -> None:
    """A real idle backstop closes the reader, but cannot certify an unseen outcome."""
    _seed_state(tmp_path)
    turn_open = asyncio.Event()
    backstop_done = asyncio.Event()
    backstop_finished = threading.Event()
    injected_event = threading.Event()
    idle_events: list[object] = []
    marker_after_backstop: list[tuple[str, str] | None] = []
    agy_status.entries = (
        [_summary("IDLE")] if status_available else [httpx.ConnectError("connection refused")]
    )
    agy_status.alive = False
    agy_status.steps = [
        _turn_step("USER_INPUT"),
        _turn_step("PLANNER_RESPONSE", "ERROR" if planner_error else "DONE"),
    ]

    def _before_read(_index: int) -> None:
        assert backstop_finished.wait(timeout=10)

    def _inject(bridge_dir: Path, *, content: str, **_kwargs: object) -> None:
        _injected(injected).append({"bridge_dir": bridge_dir, "content": content})
        injected_event.set()

    async def _discover(*_args: Any, **_kwargs: Any) -> tuple[str, int]:
        return _CONVERSATION_ID, _PORT

    async def _post(_client: object, _session_id: str, event: object) -> None:
        idle_events.append(event)

    async def _body(*, state: Any, **_kwargs: object) -> None:
        state.turn_active = True
        state.active_turn_input_at = _FRESH_INPUT_AT
        turn_open.set()
        await backstop_done.wait()

    async def _watch(*, on_quiescent: Any, **_kwargs: object) -> None:
        await turn_open.wait()
        assert await asyncio.to_thread(injected_event.wait, 10)
        await on_quiescent()
        marker_after_backstop.append(executor_mod.read_completed_agy_turn(tmp_path))
        backstop_finished.set()
        backstop_done.set()
        await asyncio.Event().wait()

    async def _on_pending(_cascade_id: str, _port: int, _pending: object) -> None:
        return None

    agy_status.before_read = _before_read
    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    monkeypatch.setattr(reader_mod, "_discover", _discover)
    monkeypatch.setattr(reader_mod, "_post_event", _post)
    monkeypatch.setattr(reader_mod, "_stream_loop", _body)
    monkeypatch.setattr(reader_mod, "_watch_for_rotation", _watch)

    async def _drive() -> list[ExecutorEvent]:
        reader = asyncio.create_task(
            reader_mod.supervise_reader(
                tmp_path,
                "conv_test",
                client=cast(httpx.AsyncClient, object()),
                on_pending_interaction=_on_pending,
            )
        )
        try:
            await asyncio.wait_for(turn_open.wait(), timeout=10)
            events = await asyncio.wait_for(_run(_executor(tmp_path), "edit the file"), timeout=10)
            await asyncio.wait_for(reader, timeout=10)
            return events
        finally:
            backstop_finished.set()
            backstop_done.set()
            if not reader.done():
                reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    events = asyncio.run(_drive())
    assert idle_events == [reader_mod._status_event(reader_mod._STATUS_IDLE)]
    assert len(events) == 1
    if status_available and not planner_error:
        assert isinstance(events[0], TurnComplete)
        assert agy_status.step_reads == [_CONVERSATION_ID]
    else:
        assert isinstance(events[0], ExecutorError)
        assert events[0].preserve_session
        assert ("turn failed" if planner_error else "terminal exited before") in events[0].message
    assert marker_after_backstop == [None]


@pytest.mark.parametrize(
    ("user_input_at", "expected_complete"),
    [(_FRESH_INPUT_AT, True), (_STALE_INPUT_AT, False)],
    ids=["reader-closed-current-turn", "reader-closed-previous-turn"],
)
def test_run_turn_uses_reader_completion_only_for_its_input(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    user_input_at: str,
    expected_complete: bool,
) -> None:
    """A reader close confirms this turn only when its input timestamp is fresh."""
    _seed_state(tmp_path)
    agy_status.entries = [httpx.ConnectError("connection refused")]
    agy_status.alive = False
    agy_status.before_read = lambda _index: record_completed_agy_turn(
        tmp_path, cascade_id=_CONVERSATION_ID, last_user_input_time=user_input_at
    )

    events = asyncio.run(_run(_executor(tmp_path), "edit the file"))

    assert len(_injected(injected)) == 1
    assert len(events) == 1
    if expected_complete:
        assert isinstance(events[0], TurnComplete)
    else:
        assert isinstance(events[0], ExecutorError)
        assert "terminal exited before" in events[0].message


@pytest.mark.parametrize(
    ("status_cascade", "marker_cascade", "expected_complete"),
    [
        (None, _CONVERSATION_ID, True),
        (None, _NEXT_CASCADE_ID, False),
        (_CONVERSATION_ID, _NEXT_CASCADE_ID, False),
        (_NEXT_CASCADE_ID, _CONVERSATION_ID, False),
        (_NEXT_CASCADE_ID, _NEXT_CASCADE_ID, True),
    ],
    ids=[
        "bridge-cascade",
        "wrong-bridge-cascade",
        "wrong-status-cascade",
        "old-cascade",
        "new-cascade",
    ],
)
def test_reader_completion_must_match_the_turn_cascade(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    status_cascade: str | None,
    marker_cascade: str,
    expected_complete: bool,
) -> None:
    """Only the observed root cascade, or the bridge binding without a status, can close."""
    _seed_state(tmp_path)
    if status_cascade is None:
        agy_status.entries = [httpx.ConnectError("connection refused")]
    else:
        agy_status.cascade_id = status_cascade
        agy_status.entries = [_summary("RUNNING"), httpx.ConnectError("connection refused")]
    agy_status.alive = False
    record_completed_agy_turn(
        tmp_path, cascade_id=marker_cascade, last_user_input_time=_FRESH_INPUT_AT
    )

    events = asyncio.run(_run(_executor(tmp_path), "edit the file"))

    assert len(events) == 1
    if expected_complete:
        assert isinstance(events[0], TurnComplete)
    else:
        assert isinstance(events[0], ExecutorError)
        assert "terminal exited before" in events[0].message


def test_reader_completion_cannot_precede_latest_observed_input(
    tmp_path: Path, injected: dict[str, object], agy_status: _AgyStatusScript
) -> None:
    """A clean close for an earlier input cannot confirm a newer observed input."""
    _seed_state(tmp_path)
    later_input_at = (_TYPED_AT + timedelta(seconds=1)).isoformat()
    agy_status.entries = [
        _summary("RUNNING"),
        _summary("RUNNING", later_input_at),
        httpx.ConnectError("connection refused"),
    ]
    agy_status.alive = False
    record_completed_agy_turn(
        tmp_path, cascade_id=_CONVERSATION_ID, last_user_input_time=_FRESH_INPUT_AT
    )

    events = asyncio.run(_run(_executor(tmp_path), "edit the file"))

    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert "terminal exited before" in events[0].message


def test_reader_history_completion_does_not_finish_a_new_turn(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A historical reply cannot complete the new turn while status reads fail."""
    _seed_state(tmp_path)
    agy_status.entries = [
        _summary("RUNNING", _FRESH_INPUT_AT),
        httpx.ConnectError("connection refused"),
    ]
    initial_poll_started = threading.Event()
    release_initial_poll = threading.Event()
    second_poll_started = threading.Event()
    release_new_reply = threading.Event()
    stop_reader = threading.Event()
    completion_marker_checked = threading.Event()
    recorded_inputs: list[str] = []
    read_markers: list[tuple[str, str] | None] = []

    def _input_step(execution_id: str, created_at: str, text: str) -> dict[str, object]:
        return {
            "type": "CORTEX_STEP_TYPE_USER_INPUT",
            "status": "CORTEX_STEP_STATUS_DONE",
            "metadata": {
                "createdAt": created_at,
                "executionId": execution_id,
                "sourceTrajectoryStepInfo": {"trajectoryId": _CONVERSATION_ID},
            },
            "userInput": {"userResponse": text},
        }

    def _reply_step(execution_id: str, step_index: int, text: str) -> dict[str, object]:
        return {
            "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
            "status": "CORTEX_STEP_STATUS_DONE",
            "metadata": {
                "executionId": execution_id,
                "sourceTrajectoryStepInfo": {
                    "trajectoryId": _CONVERSATION_ID,
                    "stepIndex": step_index,
                },
            },
            "plannerResponse": {"modifiedResponse": text, "toolCalls": []},
        }

    historical_input = _input_step("old-input", _STALE_INPUT_AT, "old question")
    historical_reply = _reply_step("old-input", 1, "old answer")
    current_input = _input_step("new-input", _FRESH_INPUT_AT, "new question")
    current_reply = _reply_step("new-input", 2, "new answer")
    historical_snapshot = [historical_input, historical_reply, current_input]
    completed_snapshot = [*historical_snapshot, current_reply]
    poll_count = 0

    def _get_steps(port: int, cascade_id: str) -> list[dict[str, object]]:
        nonlocal poll_count
        assert port == _PORT
        assert cascade_id == _CONVERSATION_ID
        current_poll = poll_count
        poll_count += 1
        if current_poll == 0:
            initial_poll_started.set()
            assert release_initial_poll.wait(timeout=10)
            return historical_snapshot
        if current_poll == 1:
            second_poll_started.set()
            assert release_new_reply.wait(timeout=10)
        return completed_snapshot

    monkeypatch.setattr(reader_mod, "get_trajectory_steps", _get_steps)

    def _reader_summaries(port: int) -> dict[str, object]:
        assert port == _PORT
        return {
            "trajectorySummaries": {
                _CONVERSATION_ID: _summary("RUNNING", _FRESH_INPUT_AT),
            }
        }

    monkeypatch.setattr(reader_mod, "get_all_cascade_trajectories", _reader_summaries)

    async def _post_event(**_kwargs: object) -> httpx.Response:
        return httpx.Response(200)

    monkeypatch.setattr(reader_mod, "post_session_event_with_retry", _post_event)

    def _before_status_read(index: int) -> None:
        if index == 0:
            assert second_poll_started.wait(timeout=10)

    agy_status.before_read = _before_status_read
    original_read_marker = executor_mod.read_completed_agy_turn

    def _read_marker(bridge_dir: Path) -> tuple[str, str] | None:
        marker = original_read_marker(bridge_dir)
        read_markers.append(marker)
        completion_marker_checked.set()
        return marker

    monkeypatch.setattr(executor_mod, "read_completed_agy_turn", _read_marker)
    monkeypatch.setattr(executor_mod, "_TURN_POLL_INTERVAL_S", 0.01)

    def _inject(bridge_dir: Path, *, content: str, **_kwargs: object) -> None:
        _injected(injected).append({"bridge_dir": bridge_dir, "content": content})
        release_initial_poll.set()

    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)

    def _record_completion(cascade_id: str, input_at: str) -> None:
        record_completed_agy_turn(tmp_path, cascade_id=cascade_id, last_user_input_time=input_at)
        recorded_inputs.append(input_at)
        if input_at == _FRESH_INPUT_AT:
            stop_reader.set()

    async def _on_pending(_cascade_id: str, _port: int, _pending: object) -> None:
        return None

    async def _drive() -> tuple[list[ExecutorEvent], bool]:
        state = reader_mod._ReaderState(
            seen=set(),
            interacted=set(),
            port=_PORT,
            turn_completion_recorder=_record_completion,
        )
        reader_task = asyncio.create_task(
            reader_mod._poll_loop(
                port=_PORT,
                cascade_id=_CONVERSATION_ID,
                client=SimpleNamespace(),
                session_id="conv_test",
                on_pending_interaction=_on_pending,
                state=state,
                poll_interval_s=0.0,
                stop=stop_reader.is_set,
            )
        )
        executor_task: asyncio.Task[list[ExecutorEvent]] | None = None
        try:
            assert await asyncio.to_thread(initial_poll_started.wait, 10)
            executor_task = asyncio.create_task(_run(_executor(tmp_path), "new question"))
            assert await asyncio.to_thread(completion_marker_checked.wait, 10)
            await asyncio.sleep(0.01)
            stayed_open = not executor_task.done()
            release_new_reply.set()
            events = await asyncio.wait_for(executor_task, timeout=10)
            await asyncio.wait_for(reader_task, timeout=10)
            return events, stayed_open
        finally:
            release_initial_poll.set()
            release_new_reply.set()
            stop_reader.set()
            if executor_task is not None and not executor_task.done():
                executor_task.cancel()
            if not reader_task.done():
                reader_task.cancel()
            await asyncio.gather(
                *(task for task in (executor_task, reader_task) if task is not None),
                return_exceptions=True,
            )

    events, stayed_open = asyncio.run(_drive())

    assert len(_injected(injected)) == 1
    assert stayed_open, "the historical reply completed the newly delivered turn"
    assert read_markers[0] == (_CONVERSATION_ID, _STALE_INPUT_AT)
    assert recorded_inputs == [_STALE_INPUT_AT, _FRESH_INPUT_AT]
    assert len(events) == 1
    assert isinstance(events[0], TurnComplete)


def test_run_turn_fails_when_agy_never_starts_the_turn(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A message agy never runs fails at the start timeout, even with no turn on screen.

    agy may have dropped it, so it must not complete as an empty success.
    """
    _seed_state(tmp_path)
    agy_status.entries = [_summary("IDLE", _STALE_INPUT_AT)]
    agy_status.screens = [False]
    monkeypatch.setattr(executor_mod, "_TURN_START_TIMEOUT_S", 0.3)
    events = asyncio.run(_run(_executor(tmp_path), "summarize the repo"))
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert "did not start a turn" in events[0].message


@pytest.mark.parametrize(
    ("stale_runs", "completes"),
    [(0, False), (4, True)],
    ids=["previous-input-finishes", "queued-behind-previous-input"],
)
def test_run_turn_needs_agy_to_record_the_message(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
    stale_runs: int,
    completes: bool,
) -> None:
    """
    agy running and finishing the input before this message does not complete it.

    A message typed while agy works on earlier input may wait behind that work, so
    the start timeout counts only once agy is no longer busy with it.
    """
    _seed_state(tmp_path)
    if completes:
        # Earlier work outlasts the start timeout, then agy runs the queued message.
        agy_status.entries = [_summary("RUNNING", _STALE_INPUT_AT)] * stale_runs
        agy_status.entries += [_summary("RUNNING"), _summary("IDLE"), _summary("IDLE")]
        agy_status.before_read = lambda index: time.sleep(0.1) if index < stale_runs else None
    else:
        agy_status.entries = [_summary("RUNNING", _STALE_INPUT_AT)]
        agy_status.entries += [_summary("IDLE", _STALE_INPUT_AT)]
    agy_status.screens = [False]
    monkeypatch.setattr(executor_mod, "_TURN_START_TIMEOUT_S", 0.2)
    events = asyncio.run(_run(_executor(tmp_path), "summarize the repo"))
    assert len(events) == 1
    if completes:
        assert isinstance(events[0], TurnComplete)
    else:
        assert isinstance(events[0], ExecutorError)
        assert "did not start a turn" in events[0].message
        assert events[0].preserve_session is True


def _recorded_step(name: str, status: str = "DONE", **planner: object) -> dict[str, object]:
    """
    Load one of the reader's recorded agy steps, optionally with another status.

    :param name: Fixture name under ``tests/fixtures/antigravity/steps``.
    :param status: Step status suffix, e.g. ``"ERROR"``.
    :param planner: Fields merged into the step's ``plannerResponse``.
    :returns: The step dict.
    """
    path = Path(__file__).parents[1] / "fixtures" / "antigravity" / "steps" / f"{name}.json"
    step = json.loads(path.read_text())
    step["status"] = f"CORTEX_STEP_STATUS_{status}"
    if planner:
        step["plannerResponse"] = {**step.get("plannerResponse", {}), **planner}
    return step


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        (
            [
                _recorded_step("user_input"),
                _recorded_step("planner_response_text", "ERROR", errorMessage="quota exceeded"),
            ],
            "Antigravity native turn failed: agy's model ended the turn with an error: "
            "quota exceeded",
        ),
        (
            [
                _recorded_step("user_input"),
                _recorded_step("planner_response_text", "ERROR"),
                _recorded_step("user_input"),
                _recorded_step("planner_response_text"),
            ],
            None,
        ),
        (httpx.ConnectError("connection refused"), "turn outcome could not be read"),
    ],
    ids=["model-error", "earlier-turn-error", "steps-unreadable"],
)
def test_run_turn_reports_how_agys_turn_ended(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
    steps: list[dict[str, object]] | Exception,
    expected: str | None,
) -> None:
    """
    A turn agy finished fails when its last planner step ended in ERROR.

    Only the turn from the last user input counts, so an earlier turn's error does
    not fail a later one, and an outcome that cannot be read is not a success.
    """
    _seed_state(tmp_path)
    agy_status.steps = steps
    monkeypatch.setattr(executor_mod, "_TURN_UNREADABLE_TIMEOUT_S", 0.0)
    events = asyncio.run(_run(_executor(tmp_path), "summarize the repo"))
    assert len(events) == 1
    assert agy_status.step_reads[0] == _CONVERSATION_ID
    if expected is None:
        assert isinstance(events[0], TurnComplete)
    else:
        assert isinstance(events[0], ExecutorError)
        assert expected in events[0].message
        assert events[0].preserve_session is True


@pytest.mark.parametrize(
    ("text", "conversation_id", "entries", "reads"),
    [
        # agy clears the screen; the reader has not moved to the new conversation yet.
        ("/clear", _CONVERSATION_ID, [_summary("IDLE", _STALE_INPUT_AT)], 3),
        ("/model", _CONVERSATION_ID, [_summary("IDLE", _STALE_INPUT_AT)], 3),
        ("/btw what changed?", _CONVERSATION_ID, [_summary("IDLE", _STALE_INPUT_AT)], 3),
        # A first message that mints no conversation leaves the placeholder.
        ("/help", _PLACEHOLDER_ID, [_summary("IDLE", _STALE_INPUT_AT)], 0),
        # A skill also resolves as ``/name``, but runs a turn agy finishes.
        (
            "/review the diff",
            _CONVERSATION_ID,
            [_summary("IDLE", _STALE_INPUT_AT)] * 2 + [_summary("RUNNING"), _summary("IDLE")],
            5,
        ),
    ],
    ids=["clear", "model-picker", "side-question", "help-first-turn", "skill-runs-a-turn"],
)
def test_run_turn_completes_a_command_agy_handles_without_a_turn(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    conversation_id: str,
    entries: list[dict[str, object] | Exception],
    reads: int,
) -> None:
    """
    One of agy's own commands completes once agy shows no turn for a few reads.
    """
    _seed_state(tmp_path, conversation_id=conversation_id)
    agy_status.entries = entries
    agy_status.screens = [False]
    monkeypatch.setattr(executor_mod, "_TURN_START_TIMEOUT_S", 5.0)
    events = asyncio.run(_run(_executor(tmp_path), text))
    assert agy_status.reads == reads
    assert len(events) == 1
    assert isinstance(events[0], TurnComplete)


def test_run_turn_holds_a_command_while_agy_shows_a_running_turn(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
) -> None:
    """
    A command does not complete while agy's screen shows a turn, or cannot be read.
    """
    _seed_state(tmp_path, conversation_id=_PLACEHOLDER_ID)
    agy_status.screens = [True, True, None, True, True, False]
    events = asyncio.run(_run(_executor(tmp_path), "/help"))
    assert agy_status.screen_reads == 5 + 3
    assert len(events) == 1
    assert isinstance(events[0], TurnComplete)


def test_run_turn_budget_counts_the_time_spent_delivering(
    tmp_path: Path,
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A slow delivery that exhausts the budget leaves completion unconfirmed.
    """
    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING")]
    clock = [0.0]

    def _slow_inject(_bridge_dir: Path, *, content: str, **_kw: object) -> None:
        clock[0] += 100.0  # delivery took the whole budget

    def _poll_elapses(_index: int) -> None:
        clock[0] += 1.0

    agy_status.before_read = _poll_elapses
    monkeypatch.setattr(executor_mod, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(executor_mod, "_TURN_COMPLETION_TIMEOUT_S", 100.0)
    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _slow_inject)
    events = asyncio.run(_run(_executor(tmp_path), "long task"))
    assert agy_status.reads == 1
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert "still running" in events[0].message


def test_run_turn_reads_agy_idle_twice_a_poll_apart(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The turn ends on the second idle read, a full poll interval after the first."""
    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING"), _summary("IDLE")]
    read_at: list[float] = []
    agy_status.before_read = lambda _index: read_at.append(time.monotonic())
    monkeypatch.setattr(executor_mod, "_TURN_POLL_INTERVAL_S", 0.05)
    events = asyncio.run(_run(_executor(tmp_path), "edit the file"))
    assert len(read_at) == 3
    assert read_at[2] - read_at[1] >= 0.045  # one poll, within the loop's clock slack
    assert isinstance(events[0], TurnComplete)


def test_run_turn_waits_for_the_first_turn_to_mint_its_cascade(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A first turn waits for the reader to record agy's new cascade, then follows it.

    agy mints the cascade only once the first typed turn arrives, so until then
    the bridge holds the launcher's placeholder and there is no status to read.
    """
    _seed_state(tmp_path, conversation_id=_PLACEHOLDER_ID)
    liveness_checks = []

    def _alive(bridge_dir: Path) -> bool:
        liveness_checks.append(bridge_dir)
        _seed_state(tmp_path)  # the reader adopts agy's freshly minted cascade
        return True

    monkeypatch.setattr(executor_mod, "agy_terminal_alive", _alive)
    events = asyncio.run(_run(_executor(tmp_path), "first task"))
    assert liveness_checks == [tmp_path]
    assert agy_status.reads == 3
    assert len(events) == 1
    assert isinstance(events[0], TurnComplete)


@pytest.mark.parametrize("delivery", ["in-flight", "finished", "none"])
def test_run_turn_rechecks_delivery_after_outcome_read(
    tmp_path: Path,
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
    delivery: str,
) -> None:
    """A stale outcome cannot complete a turn while a new steer is being delivered."""
    _seed_state(tmp_path)
    clock = [_TYPED_AT]

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
            return clock[0]

    monkeypatch.setattr(executor_mod, "datetime", _Clock)
    steps_started = threading.Event()
    release_steps = threading.Event()
    typing_started = threading.Event()
    release_typing = threading.Event()
    status_after_outcome = threading.Event()
    release_status = threading.Event()
    old_status_checked = threading.Event()
    release_recorded_status = threading.Event()
    steer_input_at = (_TYPED_AT + timedelta(seconds=1, milliseconds=1)).isoformat()
    agy_status.entries = (
        [_summary("RUNNING")]
        + [_summary("IDLE")] * 4
        + [_summary("RUNNING", steer_input_at), _summary("IDLE", steer_input_at)]
    )

    def _before_read(index: int) -> None:
        if delivery != "none" and index == 3:
            status_after_outcome.set()
            assert release_status.wait(timeout=10)
        elif delivery != "none" and index == 5:
            old_status_checked.set()
            assert release_recorded_status.wait(timeout=10)

    def _steps(_port: int, cascade_id: str) -> list[dict[str, object]]:
        agy_status.step_reads.append(cascade_id)
        if len(agy_status.step_reads) == 1:
            steps_started.set()
            assert release_steps.wait(timeout=10)
        return [_turn_step("USER_INPUT"), _turn_step("PLANNER_RESPONSE")]

    def _inject(_bridge_dir: Path, *, content: str, **_kw: object) -> None:
        if content == "steer":
            typing_started.set()
            assert release_typing.wait(timeout=10)

    agy_status.before_read = _before_read
    monkeypatch.setattr(executor_mod, "get_trajectory_steps", _steps)
    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    executor = _executor(tmp_path)

    async def _drive() -> list[ExecutorEvent]:
        turn = asyncio.create_task(_run(executor, "initial input"))
        try:
            await poll_until_async(steps_started.is_set, timeout_s=10)
            if delivery == "none":
                release_steps.set()
                return await asyncio.wait_for(turn, timeout=10)

            clock[0] = _TYPED_AT + timedelta(seconds=1)
            steer = asyncio.create_task(executor.enqueue_session_message("main", "steer"))
            await poll_until_async(typing_started.is_set, timeout_s=10)
            if delivery == "finished":
                release_typing.set()
                assert await asyncio.wait_for(steer, timeout=10)
            release_steps.set()
            await poll_until_async(
                lambda: status_after_outcome.is_set() or turn.done(), timeout_s=10
            )
            assert not turn.done(), "turn completed on the outcome from before the steer"
            if delivery == "in-flight":
                assert executor._send_lock.locked()
                release_typing.set()
                assert await asyncio.wait_for(steer, timeout=10)
            release_status.set()
            await poll_until_async(
                lambda: old_status_checked.is_set() or turn.done(), timeout_s=10
            )
            assert not turn.done(), "turn completed before agy recorded the steer"
            release_recorded_status.set()
            return await asyncio.wait_for(turn, timeout=10)
        finally:
            release_steps.set()
            release_typing.set()
            release_status.set()
            release_recorded_status.set()

    events = asyncio.run(_drive())
    assert len(events) == 1
    assert isinstance(events[0], TurnComplete)
    assert len(agy_status.step_reads) == (1 if delivery == "none" else 2)


@pytest.mark.parametrize(
    ("steer", "agy_records_steer", "expected"),
    [
        ("also update the docs", True, None),
        ("also update the docs", False, "agy did not record the steered message within 60s"),
        ("/clear", False, None),
    ],
    ids=["steer-recorded", "steer-never-recorded", "agy-command-steer"],
)
def test_run_turn_stays_open_while_a_steer_is_typed(
    tmp_path: Path,
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
    steer: str,
    agy_records_steer: bool,
    expected: str | None,
) -> None:
    """
    A steer typed into the running turn holds it open until agy records it.

    agy can read idle for a moment while Alt+M sends a steer, and can still report
    the input before it once the steer is typed; ending the turn on either would
    report it done before agy starts the steered work. A steer agy never records
    leaves the turn unconfirmed, as typing does not guarantee agy took it. One of
    agy's own commands records no input, so it does not hold the turn.
    """
    _seed_state(tmp_path)
    clock = [_TYPED_AT]
    # Each status read takes a second, so an unrecorded steer outlasts its start timeout.
    monotonic = [0.0]
    monkeypatch.setattr(executor_mod, "time", SimpleNamespace(monotonic=lambda: monotonic[0]))

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
            return clock[0]

    monkeypatch.setattr(executor_mod, "datetime", _Clock)
    steer_input_at = (_TYPED_AT + timedelta(seconds=1, milliseconds=1)).isoformat()
    # Reads 1-5 are idle on the input before the steer; from read 6 agy shows the steer.
    agy_status.entries = [_summary("RUNNING")] + [_summary("IDLE")] * 5
    if agy_records_steer:
        agy_status.entries.append(_summary("IDLE", steer_input_at))
    steer_typing = threading.Event()
    release_steer = threading.Event()

    def _before_read(index: int) -> None:
        monotonic[0] += 1.0
        if index == 1:
            # Reads 1-3 are idle while the steer is still being typed.
            assert steer_typing.wait(timeout=10)
        elif index == 4:
            release_steer.set()

    def _inject(_bridge_dir: Path, *, content: str, **_kw: object) -> None:
        if content == steer:
            steer_typing.set()
            assert release_steer.wait(timeout=10)

    agy_status.before_read = _before_read
    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    executor = _executor(tmp_path)

    async def _drive() -> tuple[list[ExecutorEvent], bool]:
        turn = asyncio.create_task(_run(executor, "edit the file"))
        await poll_until_async(lambda: agy_status.reads >= 1 or turn.done(), timeout_s=10)
        assert not turn.done(), "the turn completed before agy reported its status"
        clock[0] = _TYPED_AT + timedelta(seconds=1)
        steered = await executor.enqueue_session_message("main", steer)
        return await turn, steered

    events, steered = asyncio.run(_drive())
    assert steered is True
    assert len(events) == 1
    if expected is not None:
        assert isinstance(events[0], ExecutorError)
        assert events[0].message == f"Antigravity native turn did not finish: {expected}"
        assert events[0].preserve_session
        # Idle reads after the steer was typed, about a second apart, ran out its timeout.
        assert agy_status.reads >= 60
        return
    assert isinstance(events[0], TurnComplete)
    if agy_records_steer:
        # Idle counts only once agy shows the steer: reads 6 and 7 at the earliest.
        assert agy_status.reads >= 8
    else:
        # Idle counts once the command is typed: reads 4 and 5 at the earliest.
        assert 6 <= agy_status.reads < 60


def test_run_turn_stays_open_when_steer_queues_during_initial_delivery(
    tmp_path: Path,
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A steer queued before observation must be recorded before the turn can finish."""
    _seed_state(tmp_path)
    clock = [_TYPED_AT]

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
            return clock[0]

    monkeypatch.setattr(executor_mod, "datetime", _Clock)
    initial_typing = threading.Event()
    release_initial = threading.Event()
    before_acknowledgement = threading.Event()
    release_acknowledgement = threading.Event()
    steer_delivered = asyncio.Event()
    steer_input_at = (_TYPED_AT + timedelta(seconds=1, milliseconds=1)).isoformat()
    agy_status.entries = [_summary("IDLE")] * 3 + [_summary("IDLE", steer_input_at)]

    def _inject(_bridge_dir: Path, *, content: str, **_kw: object) -> None:
        if content == "initial input":
            initial_typing.set()
            assert release_initial.wait(timeout=10)

    def _before_read(index: int) -> None:
        if index == 3:
            before_acknowledgement.set()
            assert release_acknowledgement.wait(timeout=10)

    agy_status.before_read = _before_read
    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    executor = _executor(tmp_path)
    observe = executor._await_turn_end

    async def _observe_after_steer(*args: Any, **kwargs: Any) -> ExecutorError | None:
        await steer_delivered.wait()
        return await observe(*args, **kwargs)

    monkeypatch.setattr(executor, "_await_turn_end", _observe_after_steer)

    async def _drive() -> list[ExecutorEvent]:
        turn = asyncio.create_task(_run(executor, "initial input"))
        steer: asyncio.Task[bool] | None = None
        try:
            assert await asyncio.to_thread(initial_typing.wait, 10)
            steer = asyncio.create_task(executor.enqueue_session_message("main", "steer"))
            await asyncio.sleep(0)
            assert executor._send_lock.locked() and not steer.done()
            clock[0] = _TYPED_AT + timedelta(seconds=1)
            release_initial.set()
            assert await asyncio.wait_for(steer, timeout=10)
            steer_delivered.set()
            await poll_until_async(
                lambda: before_acknowledgement.is_set() or turn.done(), timeout_s=10
            )
            assert not turn.done(), "turn completed before agy recorded the queued steer"
            release_acknowledgement.set()
            return await asyncio.wait_for(turn, timeout=10)
        finally:
            release_initial.set()
            release_acknowledgement.set()
            steer_delivered.set()
            if steer is not None and not steer.done():
                steer.cancel()
            if not turn.done():
                turn.cancel()
            await asyncio.gather(*(task for task in (turn, steer) if task), return_exceptions=True)

    events = asyncio.run(_drive())
    assert len(events) == 1 and isinstance(events[0], TurnComplete)
    assert agy_status.reads >= 5


def test_run_turn_ignores_the_pre_steer_completion_while_status_is_unreadable(
    tmp_path: Path,
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The reader's record that agy finished the input before a steer does not end the turn.

    agy finishes the first input and the reader records it, then a steer is typed
    while agy's status cannot be read. Completing on that record would report the
    turn done before agy has run the steer, during typing or after it.
    """
    _seed_state(tmp_path)
    clock = [_TYPED_AT]

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
            return clock[0]

    monkeypatch.setattr(executor_mod, "datetime", _Clock)
    agy_status.entries = [
        _summary("RUNNING", _FRESH_INPUT_AT),
        httpx.ConnectError("connection refused"),
    ]
    steer_typing = threading.Event()
    release_steer = threading.Event()

    def _before_read(index: int) -> None:
        if index == 1:
            assert steer_typing.wait(timeout=10)
            record_completed_agy_turn(
                tmp_path, cascade_id=_CONVERSATION_ID, last_user_input_time=_FRESH_INPUT_AT
            )
        elif index == 3:
            release_steer.set()
        elif index == 5:
            # Reads 4 and 5 follow the steer; then agy's terminal goes away.
            agy_status.alive = False

    def _inject(_bridge_dir: Path, *, content: str, **_kw: object) -> None:
        if content == "also update the docs":
            steer_typing.set()
            assert release_steer.wait(timeout=10)

    agy_status.before_read = _before_read
    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    executor = _executor(tmp_path)

    async def _drive() -> tuple[list[ExecutorEvent], bool]:
        turn = asyncio.create_task(_run(executor, "edit the file"))
        await poll_until_async(lambda: agy_status.reads >= 1 or turn.done(), timeout_s=10)
        assert not turn.done(), "the turn completed before agy reported its status"
        clock[0] = _TYPED_AT + timedelta(seconds=1)
        steered = await executor.enqueue_session_message("main", "also update the docs")
        return await turn, steered

    events, steered = asyncio.run(_drive())
    assert steered is True
    assert agy_status.reads >= 6
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert "terminal exited before" in events[0].message


@pytest.mark.parametrize("input_source", ["refused-steer", "delivered-steer", "direct-terminal"])
def test_run_turn_completes_on_the_reader_record_for_the_last_delivered_input(
    tmp_path: Path,
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
    input_source: str,
) -> None:
    """
    The reader's clean close confirms the last input even if it came directly from the TUI.
    """
    _seed_state(tmp_path)
    clock = [_TYPED_AT]

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
            return clock[0]

    monkeypatch.setattr(executor_mod, "datetime", _Clock)
    monkeypatch.setattr(executor_mod, "_TURN_UNREADABLE_TIMEOUT_S", 2.0)
    steer_input_at = (_TYPED_AT + timedelta(seconds=1, milliseconds=1)).isoformat()
    agy_status.entries = [_summary("RUNNING"), httpx.ConnectError("connection refused")]
    steer_done = threading.Event()
    recorded_inputs: list[str] = []

    def _record(cascade_id: str, input_at: str) -> None:
        recorded_inputs.append(input_at)
        record_completed_agy_turn(tmp_path, cascade_id=cascade_id, last_user_input_time=input_at)

    async def _reader_closes_the_turn() -> None:
        async def _post(*_args: object) -> None:
            return None

        monkeypatch.setattr(reader_mod, "_post_event", _post)
        state = reader_mod._ReaderState(
            seen=set(), interacted=set(), turn_completion_recorder=_record
        )
        steps = [_recorded_step("user_input")]
        steps[0]["metadata"]["createdAt"] = _FRESH_INPUT_AT
        if input_source != "refused-steer":
            steps.append(_recorded_step("user_input"))
            steps[1]["metadata"]["createdAt"] = steer_input_at
            steps[1]["metadata"]["executionId"] = "steer"
        steps.append(_recorded_step("planner_response_text"))
        for step in steps:
            await reader_mod._process_committed_step(
                step,
                client=cast(httpx.AsyncClient, object()),
                session_id="session",
                cascade_id=_CONVERSATION_ID,
                state=state,
                on_pending_interaction=cast(Any, None),
            )

    def _before_read(index: int) -> None:
        if index == 1:
            assert steer_done.wait(timeout=10)
            asyncio.run(_reader_closes_the_turn())
            agy_status.alive = False

    def _inject(_bridge_dir: Path, *, content: str, **_kw: object) -> None:
        if content == "also update the docs" and input_source == "refused-steer":
            raise AgyMessageNotSentError("agy's input box was not empty")

    agy_status.before_read = _before_read
    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    executor = _executor(tmp_path)

    async def _drive() -> tuple[list[ExecutorEvent], bool | None]:
        turn = asyncio.create_task(_run(executor, "edit the file"))
        await poll_until_async(lambda: agy_status.reads >= 1 or turn.done(), timeout_s=10)
        assert not turn.done(), "the turn completed before agy reported its status"
        clock[0] = _TYPED_AT + timedelta(seconds=1)
        steered = None
        if input_source != "direct-terminal":
            steered = await executor.enqueue_session_message("main", "also update the docs")
        steer_done.set()
        return await turn, steered

    events, steered = asyncio.run(_drive())
    assert (
        steered
        is {"refused-steer": False, "delivered-steer": True, "direct-terminal": None}[input_source]
    )
    assert recorded_inputs == [
        _FRESH_INPUT_AT if input_source == "refused-steer" else steer_input_at
    ]
    assert len(events) == 1
    assert isinstance(events[0], TurnComplete)


@pytest.mark.parametrize(
    ("watchdog_s", "budget_s"),
    [(3600.0, 3000.0), (300.0, 240.0), (120.0, 90.0), (30.0, 22.5), (0.0, 3000.0)],
    ids=["default", "lowered", "short", "below-margin", "disabled"],
)
def test_turn_wait_budget_stays_under_the_harness_idle_watchdog(
    monkeypatch: pytest.MonkeyPatch, watchdog_s: float, budget_s: float
) -> None:
    """
    The turn wait ends before the idle watchdog, which would replay and re-type the turn.
    """
    monkeypatch.setattr(_scaffold, "_TURN_IDLE_TIMEOUT_S", watchdog_s)
    assert executor_mod._turn_wait_budget_s() == budget_s


@pytest.mark.parametrize(
    ("text", "expected"),
    [("run the tests", "still running"), ("/clear", "did not start a turn")],
    ids=["stalled-status-read", "slow-reads-in-sequence"],
)
def test_run_turn_fails_before_the_watchdog_when_reads_of_agy_are_slow(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    expected: str,
) -> None:
    """
    Reads of agy that stall, or are each slow in turn, end the turn inside its budget.

    Waiting them out would run past the harness idle watchdog, which replays the
    turn and types the prompt into agy a second time.
    """
    _seed_state(tmp_path)
    watchdog_s = 4.0
    monkeypatch.setattr(_scaffold, "_TURN_IDLE_TIMEOUT_S", watchdog_s)
    unstall = threading.Event()
    if expected == "still running":
        agy_status.entries = [_summary("RUNNING")]

        def _stall(index: int) -> None:
            if index == 1:
                assert unstall.wait(timeout=10)

        agy_status.before_read = _stall
    else:
        # Each read answers, but status, liveness and screen together outlast the budget.
        agy_status.entries = [httpx.ConnectError("connection refused")]
        agy_status.before_read = lambda _index: time.sleep(1.0)

        def _slow_alive(_bridge_dir: Path) -> bool:
            time.sleep(0.9)
            return True

        def _slow_screen(_bridge_dir: Path) -> bool | None:
            time.sleep(0.9)
            return None

        monkeypatch.setattr(executor_mod, "agy_terminal_alive", _slow_alive)
        monkeypatch.setattr(executor_mod, "agy_turn_on_screen", _slow_screen)

    async def _drive() -> tuple[list[ExecutorEvent], float]:
        began = time.monotonic()
        try:
            events = await _run(_executor(tmp_path), text)
        finally:
            unstall.set()
        return events, time.monotonic() - began

    events, elapsed_s = asyncio.run(_drive())
    assert elapsed_s < watchdog_s
    assert len(_injected(injected)) == 1
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert events[0].preserve_session is True
    assert expected in events[0].message


def test_abandoned_status_read_cannot_clear_the_next_turns_target(
    tmp_path: Path,
    injected: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timed-out status worker cannot invalidate a newer turn's RPC target."""
    del injected
    _seed_state(tmp_path)
    executor = _executor(tmp_path)
    old_read_started = threading.Event()
    release_old_read = threading.Event()
    old_read_finished = threading.Event()
    new_steps_started = threading.Event()
    next_port = _PORT + 1
    budget = [0.2]
    monkeypatch.setattr(executor_mod, "_turn_wait_budget_s", lambda: budget[0])
    monkeypatch.setattr(executor_mod, "_TURN_READ_GRACE_S", 0.1)
    monkeypatch.setattr(
        executor_mod,
        "resolve_language_server_port",
        lambda cascade_id: {_CONVERSATION_ID: _PORT, _NEXT_CASCADE_ID: next_port}[cascade_id],
    )

    def _summaries(port: int) -> dict[str, object]:
        if port == _PORT:
            old_read_started.set()
            assert release_old_read.wait(timeout=10)
            raise httpx.ConnectError("old connection failed")
        assert port == next_port
        return {"trajectorySummaries": {_NEXT_CASCADE_ID: _summary("IDLE")}}

    monkeypatch.setattr(executor_mod, "get_all_cascade_trajectories", _summaries)
    read_status = executor._read_agy_run_status

    def _read_status() -> executor_mod._AgyRunStatus | None:
        first = not old_read_started.is_set()
        try:
            return read_status()
        finally:
            if first:
                old_read_finished.set()

    monkeypatch.setattr(executor, "_read_agy_run_status", _read_status)

    def _steps(port: int, cascade_id: str) -> list[dict[str, object]]:
        assert (port, cascade_id) == (next_port, _NEXT_CASCADE_ID)
        new_steps_started.set()
        release_old_read.set()
        assert old_read_finished.wait(timeout=10)
        assert executor._status_target == (_NEXT_CASCADE_ID, next_port)
        return [_turn_step("USER_INPUT"), _turn_step("PLANNER_RESPONSE")]

    monkeypatch.setattr(executor_mod, "get_trajectory_steps", _steps)

    async def _drive() -> tuple[list[ExecutorEvent], list[ExecutorEvent]]:
        try:
            first = await _run(executor, "first turn")
            assert old_read_started.is_set() and not old_read_finished.is_set()
            _seed_state(tmp_path, conversation_id=_NEXT_CASCADE_ID)
            budget[0] = 10.0
            second = await _run(executor, "second turn")
            assert new_steps_started.is_set()
            assert await asyncio.to_thread(executor._read_agy_run_status) is not None
            assert await asyncio.to_thread(executor._read_agy_steps, _NEXT_CASCADE_ID) is not None
            return first, second
        finally:
            release_old_read.set()

    first, second = asyncio.run(_drive())
    assert len(first) == 1 and isinstance(first[0], ExecutorError)
    assert first[0].preserve_session
    assert len(second) == 1 and isinstance(second[0], TurnComplete)


# ---------------------------------------------------------------------------
# enqueue_session_message (mid-turn steering)
# ---------------------------------------------------------------------------


def test_enqueue_session_message_delivers(tmp_path: Path, injected: dict[str, object]) -> None:
    """``enqueue_session_message`` injects the steer via the same TUI path and returns True."""
    _seed_state(tmp_path)
    result = asyncio.run(_executor(tmp_path).enqueue_session_message("main", "steer me"))
    assert result is True
    assert _injected(injected)[0]["content"] == "steer me"


def test_enqueue_session_message_empty_returns_false(
    tmp_path: Path, injected: dict[str, object]
) -> None:
    """Enqueuing empty content returns False without injecting."""
    _seed_state(tmp_path)
    result = asyncio.run(_executor(tmp_path).enqueue_session_message("main", ""))
    assert result is False
    assert _injected(injected) == []


def test_enqueue_session_message_inject_failure_returns_false(
    tmp_path: Path, injected: dict[str, object]
) -> None:
    """A steer agy never got returns False, so the runner sends its copy later."""
    _seed_state(tmp_path)
    injected["raise"] = AgyMessageNotSentError("agy is asking whether to trust /work/repo")
    result = asyncio.run(_executor(tmp_path).enqueue_session_message("main", "steer"))
    assert result is False


def test_enqueue_session_message_failure_after_submit_is_not_resent(
    tmp_path: Path, injected: dict[str, object]
) -> None:
    """agy may already hold a steer that failed after its submit key, so it is not resent."""
    _seed_state(tmp_path)
    injected["raise"] = RuntimeError("agy did not accept the submitted message")
    with pytest.raises(InjectionDeliveryAmbiguous, match="did not accept the submitted message"):
        asyncio.run(_executor(tmp_path).enqueue_session_message("main", "steer"))


# ---------------------------------------------------------------------------
# interrupt_session (confirmed RPC interruption)
# ---------------------------------------------------------------------------


@pytest.fixture
def cancel_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[Path]:
    """Respond to real RPC calls with RUNNING, then IDLE after cancellation."""
    from omnigent.harnesses.antigravity_native import interrupt, rpc

    cancels: list[Path] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/CancelCascadeInvocation"):
            cancels.append(tmp_path)
            return httpx.Response(200, json={})
        assert request.url.path.endswith("/GetAllCascadeTrajectories")
        status = "IDLE" if cancels else "RUNNING"
        return httpx.Response(
            200,
            json={"trajectorySummaries": {_CONVERSATION_ID: _summary(status, _FRESH_INPUT_AT)}},
        )

    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(handle))
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda _port: "test-token")
    monkeypatch.setattr(interrupt, "resolve_language_server_port", lambda *_args, **_kw: _PORT)
    return cancels


def test_interrupt_ends_the_running_turn_as_cancelled(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
) -> None:
    """
    An interrupt presses agy's cancel key once and ends the waiting turn as cancelled.
    """
    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING", _FRESH_INPUT_AT)]
    executor = _executor(tmp_path)

    async def _drive() -> tuple[list[ExecutorEvent], bool]:
        turn = asyncio.create_task(_run(executor, "count to a thousand"))
        await poll_until_async(lambda: agy_status.reads >= 1 or turn.done(), timeout_s=10)
        assert not turn.done(), "the turn completed while agy was still running"
        stopped = await executor.interrupt_session("main")
        return await asyncio.wait_for(turn, timeout=10), stopped

    events, stopped = asyncio.run(_drive())
    assert stopped is True
    assert cancel_key == [tmp_path]
    assert len(events) == 1
    assert isinstance(events[0], TurnCancelled)


def test_interrupt_after_turn_finishes_naturally(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
) -> None:
    """A completed turn and an idle cascade need no cancellation RPC."""
    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING", _FRESH_INPUT_AT), _summary("IDLE", _FRESH_INPUT_AT)]
    executor = _executor(tmp_path)

    async def drive() -> tuple[list[ExecutorEvent], bool]:
        events = await _run(executor, "count")
        assert executor._turn_interrupt is None
        return events, await executor.interrupt_session("main")

    events, stopped = asyncio.run(drive())
    assert isinstance(events[0], TurnComplete)
    assert stopped is True
    assert cancel_key == []


def test_interrupt_after_natural_completion_before_turn_finalization(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
) -> None:
    """A fresh idle status after the turn ran needs no cancellation RPC."""
    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING", _FRESH_INPUT_AT), _summary("IDLE", _FRESH_INPUT_AT)]
    reading_idle, release = threading.Event(), threading.Event()

    def before_read(index: int) -> None:
        if index == 1:
            reading_idle.set()
            assert release.wait(timeout=5)

    agy_status.before_read = before_read
    executor = _executor(tmp_path)

    async def drive() -> tuple[list[ExecutorEvent], bool]:
        turn = asyncio.create_task(_run(executor, "count"))
        assert await asyncio.to_thread(reading_idle.wait, 5)
        interrupt = asyncio.create_task(executor.interrupt_session("main"))
        await poll_until_async(
            lambda: (
                executor._turn_interrupt is not None
                and executor._turn_interrupt.requested.is_set()
            ),
            timeout_s=5,
        )
        release.set()
        return await asyncio.wait_for(turn, 5), await asyncio.wait_for(interrupt, 5)

    events, stopped = asyncio.run(drive())
    assert stopped is True
    assert isinstance(events[0], TurnComplete)
    assert cancel_key == []
    assert 0 < agy_status.read_timeouts[-1] <= executor_mod._STOP_STATUS_READ_TIMEOUT_S


@pytest.mark.parametrize("planner_status", ["DONE", "ERROR"])
def test_interrupt_between_idle_reads_after_natural_completion(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
    monkeypatch: pytest.MonkeyPatch,
    planner_status: str,
) -> None:
    """A completed observed turn stays successful while its second idle read is pending."""
    from omnigent.harnesses.antigravity_native import interrupt
    from omnigent.harnesses.antigravity_native.bridge import read_confirmed_agy_interrupt

    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING"), _summary("IDLE")]
    agy_status.steps = [_turn_step("USER_INPUT"), _turn_step("PLANNER_RESPONSE", planner_status)]
    monkeypatch.setattr(executor_mod, "_TURN_POLL_INTERVAL_S", 1.0)
    stop_reads: list[bool] = []

    def read_for_stop(_port: int, **_kwargs: object) -> dict[str, object]:
        stop_reads.append(True)
        return {"trajectorySummaries": {_CONVERSATION_ID: _summary("IDLE")}}

    monkeypatch.setattr(interrupt, "get_all_cascade_trajectories", read_for_stop)
    executor = _executor(tmp_path)

    async def drive() -> tuple[list[ExecutorEvent], InterruptOutcome]:
        turn = asyncio.create_task(_run(executor, "count"))
        await poll_until_async(lambda: agy_status.reads >= 2 or turn.done(), timeout_s=5)
        assert agy_status.reads == 2 and not turn.done()
        outcome = await executor.interrupt_session_outcome("main")
        return await asyncio.wait_for(turn, 5), outcome

    events, outcome = asyncio.run(drive())
    assert outcome is (
        InterruptOutcome.ALREADY_FINISHED if planner_status == "DONE" else InterruptOutcome.FAILED
    )
    assert len(events) == 1
    assert isinstance(events[0], TurnComplete if planner_status == "DONE" else ExecutorError)
    assert agy_status.step_reads == [_CONVERSATION_ID]
    assert stop_reads == [True]
    assert cancel_key == []
    assert read_confirmed_agy_interrupt(tmp_path) is None


@pytest.mark.parametrize("status", ["idle", "running", "unreadable"])
def test_interrupt_after_turn_registration_cleared_checks_rpc(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
    status: str,
) -> None:
    """A cleared turn succeeds only on a readable idle status."""
    _seed_state(tmp_path)
    agy_status.entries = [
        httpx.ConnectError("unavailable") if status == "unreadable" else _summary(status.upper())
    ]
    executor = _executor(tmp_path)
    assert asyncio.run(executor.interrupt_session("main")) is (status == "idle")
    assert agy_status.reads == 1
    assert cancel_key == []


@pytest.mark.parametrize("status", ["idle", "running", "unreadable"])
def test_interrupt_after_registered_turn_completed_checks_rpc(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
    status: str,
) -> None:
    """An explicit natural-completion outcome still requires readable idle status."""
    _seed_state(tmp_path)
    agy_status.entries = [
        httpx.ConnectError("unavailable") if status == "unreadable" else _summary(status.upper())
    ]
    executor = _executor(tmp_path)

    async def drive() -> bool:
        turn = executor_mod._TurnInterrupt()
        turn.outcome.set_result(InterruptOutcome.ALREADY_FINISHED)
        executor._turn_interrupt = turn
        return await executor.interrupt_session("main")

    assert asyncio.run(drive()) is (status == "idle")
    assert agy_status.reads == 1
    assert cancel_key == []


def test_interrupt_of_finished_turn_rejects_another_running_root(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
) -> None:
    """The session's idle cascade cannot hide a different running root."""
    _seed_state(tmp_path)
    agy_status.entries = [_summary("IDLE", _FRESH_INPUT_AT)]
    agy_status.other_summaries = {_NEXT_CASCADE_ID: _summary("RUNNING", _FRESH_INPUT_AT)}
    assert asyncio.run(_executor(tmp_path).interrupt_session("main")) is False
    assert agy_status.reads == 1
    assert cancel_key == []


def test_interrupt_of_finished_turn_rejects_a_newly_registered_turn(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
) -> None:
    """An idle read must not confirm a different turn that arrived during the read."""
    _seed_state(tmp_path)
    agy_status.entries = [_summary("IDLE", _FRESH_INPUT_AT)]
    reading, release = threading.Event(), threading.Event()

    def before_read(index: int) -> None:
        reading.set()
        assert release.wait(timeout=5)

    agy_status.before_read = before_read
    executor = _executor(tmp_path)

    async def drive() -> bool:
        interrupt = asyncio.create_task(executor.interrupt_session("main"))
        assert await asyncio.to_thread(reading.wait, 5)
        executor._turn_interrupt = executor_mod._TurnInterrupt()
        release.set()
        return await asyncio.wait_for(interrupt, 5)

    assert asyncio.run(drive()) is False
    assert cancel_key == []


@pytest.mark.parametrize("outcome", ["still-running", "rpc-error"])
def test_interrupt_reports_a_turn_agy_did_not_stop(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    """An unconfirmed RPC stop fails the turn without destroying the session."""
    from omnigent.harnesses.antigravity_native import interrupt, rpc

    _seed_state(tmp_path)
    monkeypatch.setattr(interrupt, "resolve_language_server_port", lambda *_args, **_kw: _PORT)
    agy_status.entries = [_summary("RUNNING", _FRESH_INPUT_AT)]
    presses: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/CancelCascadeInvocation"):
            presses.append("cancel")
            return httpx.Response(503 if outcome == "rpc-error" else 200, json={})
        assert request.url.path.endswith("/GetAllCascadeTrajectories")
        return httpx.Response(
            200,
            json={"trajectorySummaries": {_CONVERSATION_ID: _summary("RUNNING", _FRESH_INPUT_AT)}},
        )

    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(handle))
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda _port: "test-token")
    monkeypatch.setattr(executor_mod, "_INTERRUPT_CONFIRM_TIMEOUT_S", budget(0.3))
    executor = _executor(tmp_path)

    async def _drive() -> tuple[list[ExecutorEvent], bool]:
        turn = asyncio.create_task(_run(executor, "count to a thousand"))
        await poll_until_async(lambda: agy_status.reads >= 1 or turn.done(), timeout_s=10)
        stopped = await executor.interrupt_session("main")
        return await asyncio.wait_for(turn, timeout=2), stopped

    events, stopped = asyncio.run(_drive())
    assert stopped is False
    assert presses == ["cancel"]
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert "confirm" in events[0].message
    assert events[0].preserve_session is True


def test_interrupt_does_not_cancel_new_input_on_the_observed_root(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The RPC must reject a new input that replaced the observed running turn."""
    from omnigent.harnesses.antigravity_native import interrupt, rpc

    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING")]
    monkeypatch.setattr(executor_mod, "_TURN_POLL_INTERVAL_S", 1.0)
    monkeypatch.setattr(interrupt, "resolve_language_server_port", lambda *_args, **_kw: _PORT)
    newer_input = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
    cancels: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/CancelCascadeInvocation"):
            cancels.append(json.loads(request.content)["cascadeId"])
            return httpx.Response(200, json={})
        return httpx.Response(
            200,
            json={
                "trajectorySummaries": {
                    _CONVERSATION_ID: _summary("RUNNING", newer_input),
                }
            },
        )

    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(handle))
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda _port: "test-token")
    executor = _executor(tmp_path)

    async def drive() -> tuple[bool, list[ExecutorEvent]]:
        turn = asyncio.create_task(_run(executor, "run the task"))
        await poll_until_async(
            lambda: (
                executor._turn_interrupt is not None
                and executor._turn_interrupt.running_cascade_id is not None
            ),
            timeout_s=5,
        )
        stopped = await executor.interrupt_session("main")
        return stopped, await asyncio.wait_for(turn, 5)

    stopped, events = asyncio.run(drive())
    assert not stopped
    assert not cancels
    assert isinstance(events[0], ExecutorError)


def test_interrupt_targets_running_root_not_typed_completion_root(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The typed root used for completion must not determine the RPC stop target."""
    from omnigent.harnesses.antigravity_native import interrupt, rpc

    _seed_state(tmp_path)
    newer_input = (_TYPED_AT + timedelta(seconds=1)).isoformat()
    agy_status.entries = [_summary("IDLE", newer_input)]
    agy_status.other_summaries = {_NEXT_CASCADE_ID: _summary("RUNNING")}
    monkeypatch.setattr(executor_mod, "_TURN_POLL_INTERVAL_S", 1.0)
    monkeypatch.setattr(interrupt, "resolve_language_server_port", lambda *_args, **_kw: _PORT)
    cancels: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/CancelCascadeInvocation"):
            cancels.append(json.loads(request.content)["cascadeId"])
            return httpx.Response(200, json={})
        assert request.url.path.endswith("/GetAllCascadeTrajectories")
        return httpx.Response(
            200,
            json={
                "trajectorySummaries": {
                    _CONVERSATION_ID: _summary("IDLE", newer_input),
                    _NEXT_CASCADE_ID: _summary("IDLE" if cancels else "RUNNING"),
                }
            },
        )

    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(handle))
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda _port: "test-token")
    executor = _executor(tmp_path)

    async def drive() -> tuple[bool, list[ExecutorEvent]]:
        turn = asyncio.create_task(_run(executor, "run the task"))
        await poll_until_async(lambda: agy_status.reads >= 1 or turn.done(), timeout_s=5)
        assert not turn.done()
        stopped = await executor.interrupt_session("main")
        return stopped, await asyncio.wait_for(turn, 5)

    stopped, events = asyncio.run(drive())
    assert stopped
    assert cancels == [_NEXT_CASCADE_ID]
    assert isinstance(events[0], TurnCancelled)


@pytest.mark.parametrize(
    "cancelled_step",
    [
        _turn_step("PLANNER_RESPONSE", "ERROR", error={"shortError": "context canceled by user"}),
        _turn_step("RUN_COMMAND", "CANCELED", metadata={"toolAction": "Run a command"}),
    ],
    ids=["planner", "tool"],
)
def test_cancelled_turn_outcome_is_not_a_model_error(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    cancelled_step: dict[str, object],
) -> None:
    """A user-cancelled planner or tool closes the executor turn as cancelled."""
    _seed_state(tmp_path)
    agy_status.steps = [_turn_step("USER_INPUT"), cancelled_step]
    events = asyncio.run(_run(_executor(tmp_path), "run the task"))
    assert len(events) == 1
    assert isinstance(events[0], TurnCancelled)


def test_interrupt_abandons_the_final_outcome_read(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A blocked final steps read cannot prevent the cancel RPC."""
    _seed_state(tmp_path)
    agy_status.entries = [_summary("IDLE")]
    reading = threading.Event()
    release = threading.Event()

    def steps(_port: int, _cascade_id: str) -> list[dict[str, object]]:
        reading.set()
        assert release.wait(timeout=5)
        return [_turn_step("USER_INPUT"), _turn_step("PLANNER_RESPONSE")]

    monkeypatch.setattr(executor_mod, "get_trajectory_steps", steps)
    executor = _executor(tmp_path)

    async def drive() -> tuple[bool, list[ExecutorEvent]]:
        turn = asyncio.create_task(_run(executor, "run the task"))
        try:
            assert await asyncio.to_thread(reading.wait, 5)
            stopped = await executor.interrupt_session("main")
            assert cancel_key == [tmp_path]
            return stopped, await asyncio.wait_for(turn, 5)
        finally:
            release.set()

    stopped, events = asyncio.run(drive())
    assert stopped
    assert isinstance(events[0], TurnCancelled)


def test_finished_confirmation_rejects_turn_that_starts_and_finishes_during_read(
    tmp_path: Path, injected: dict[str, object], agy_status: _AgyStatusScript
) -> None:
    """A newer turn invalidates an idle read even if it has already unregistered."""
    _seed_state(tmp_path)
    agy_status.entries = [_summary("IDLE")]
    executor = _executor(tmp_path)
    agy_status.before_read = lambda _index: setattr(
        executor, "_turn_generation", executor._turn_generation + 1
    )
    assert asyncio.run(executor.interrupt_session_outcome("main")) is InterruptOutcome.FAILED


def test_interrupt_reads_agy_status_with_a_short_timeout(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Once a stop is requested, a slow status read cannot hold it up for the RPC's usual 30s.

    The stop lands before agy shows the turn running, so it waits on further reads.
    """
    _seed_state(tmp_path)
    agy_status.entries = [_summary("IDLE")]
    agy_status.screens = [False, True]
    monkeypatch.setattr(executor_mod, "_TURN_POLL_INTERVAL_S", 60.0)
    executor = _executor(tmp_path)

    async def _drive() -> tuple[bool, list[ExecutorEvent], float]:
        turn = asyncio.create_task(_run(executor, "count to a million"))
        await poll_until_async(lambda: agy_status.reads > 0, timeout_s=5)
        began = time.monotonic()
        stopped = await executor.interrupt_session("main")
        elapsed = time.monotonic() - began
        return stopped, await asyncio.wait_for(turn, timeout=5), elapsed

    stopped, events, elapsed = asyncio.run(_drive())
    assert stopped is True
    assert len(cancel_key) == 1
    assert isinstance(events[0], TurnCancelled)
    # The only executor status read used the normal timeout. Stop wakes the wait and
    # sends its own cancellation/status RPCs under the interrupt deadline.
    assert agy_status.read_timeouts == [None]
    assert elapsed < executor_mod._INTERRUPT_CONFIRM_TIMEOUT_S


def test_interrupt_abandons_in_flight_status_read_and_ignores_its_late_result(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop dispatches during a held read; its late failure cannot evict a newer target."""
    del agy_status
    _seed_state(tmp_path)
    old_read_started = threading.Event()
    release_old_read = threading.Event()
    old_read_finished = threading.Event()

    def _status_read(port: int, *, timeout_s: float | None = None) -> dict[str, object]:
        if port == _PORT:
            old_read_started.set()
            try:
                assert release_old_read.wait(timeout=5)
                raise httpx.ConnectError("late failure from the abandoned read")
            finally:
                old_read_finished.set()
        assert port == _PORT + 1
        return {"trajectorySummaries": {_NEXT_CASCADE_ID: _summary("IDLE", _FRESH_INPUT_AT)}}

    def _resolve(conversation_id: str, *, timeout_s: float | None = None) -> int | None:
        del timeout_s
        if conversation_id == _CONVERSATION_ID:
            return _PORT
        if conversation_id == _NEXT_CASCADE_ID:
            return _PORT + 1
        return None

    monkeypatch.setattr(executor_mod, "get_all_cascade_trajectories", _status_read)
    monkeypatch.setattr(executor_mod, "resolve_language_server_port", _resolve)
    executor = _executor(tmp_path)

    async def _drive() -> tuple[bool, list[ExecutorEvent], float]:
        turn = asyncio.create_task(_run(executor, "count to a million"))
        assert await asyncio.to_thread(old_read_started.wait, 5)
        began = time.monotonic()
        stopped = await executor.interrupt_session("main")
        elapsed = time.monotonic() - began
        assert len(cancel_key) == 1, "Stop did not dispatch agy's cancel RPC"
        assert elapsed < executor_mod._INTERRUPT_CONFIRM_TIMEOUT_S

        write_bridge_state(
            tmp_path,
            AntigravityNativeBridgeState(session_id="conv_test", conversation_id=_NEXT_CASCADE_ID),
        )
        latest = await asyncio.to_thread(executor._read_agy_run_status, stopping=True)
        assert latest is not None
        assert latest.cascade_id == _NEXT_CASCADE_ID
        release_old_read.set()
        assert await asyncio.to_thread(old_read_finished.wait, 5)
        assert executor._status_target == (_NEXT_CASCADE_ID, _PORT + 1)
        return stopped, await asyncio.wait_for(turn, timeout=5), elapsed

    try:
        stopped, events, elapsed = asyncio.run(_drive())
    finally:
        release_old_read.set()
    assert stopped is True
    assert elapsed < executor_mod._INTERRUPT_CONFIRM_TIMEOUT_S
    assert isinstance(events[0], TurnCancelled)


@pytest.mark.parametrize("starts", [True, False], ids=["turn-appears", "bound-reached"])
@pytest.mark.parametrize(
    "input_at", [_STALE_INPUT_AT, _FRESH_INPUT_AT], ids=["old-input", "new-input"]
)
def test_interrupt_waits_for_agy_to_show_the_turn_before_pressing(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
    starts: bool,
    input_at: str,
) -> None:
    """An idle snapshot does not prove a delayed turn has finished."""
    from omnigent.harnesses.antigravity_native import interrupt, rpc

    _seed_state(tmp_path)
    agy_status.entries = [_summary("IDLE", input_at)]
    monkeypatch.setattr(executor_mod, "_TURN_POLL_INTERVAL_S", 1.0)
    calls: list[str] = []
    reads = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal reads
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append(method)
        if method == "CancelCascadeInvocation":
            return httpx.Response(200, json={})
        assert method == "GetAllCascadeTrajectories"
        reads += 1
        status = (
            "RUNNING"
            if starts and reads > 1 and "CancelCascadeInvocation" not in calls
            else "IDLE"
        )
        return httpx.Response(
            200,
            json={"trajectorySummaries": {_CONVERSATION_ID: _summary(status, _FRESH_INPUT_AT)}},
        )

    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(handle))
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda _port: "test-token")
    monkeypatch.setattr(interrupt, "resolve_language_server_port", lambda *_args, **_kw: _PORT)
    # Keep bound-reached rows fast; successful stops use the product confirmation budget.
    if not starts:
        monkeypatch.setattr(executor_mod, "_INTERRUPT_CONFIRM_TIMEOUT_S", 0.4)
    executor = _executor(tmp_path)

    async def _drive() -> tuple[list[ExecutorEvent], bool]:
        turn = asyncio.create_task(_run(executor, "long task"))
        await poll_until_async(lambda: agy_status.reads >= 1 or turn.done(), timeout_s=10)
        assert executor._turn_interrupt is not None
        assert executor._turn_interrupt.running_cascade_id is None
        stopped = await executor.interrupt_session("main")
        return await asyncio.wait_for(turn, timeout=5), stopped

    events, stopped = asyncio.run(_drive())
    assert stopped is starts
    assert calls.count("CancelCascadeInvocation") == int(starts)
    if starts:
        assert calls.index("CancelCascadeInvocation") > calls.index("GetAllCascadeTrajectories", 1)
    assert isinstance(events[0], TurnCancelled if starts else ExecutorError)


def test_interrupt_reaches_a_later_turn_after_an_earlier_one_ends(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An earlier turn ending after a later one starts leaves the later turn's interrupt intact.

    The adapter starts the next turn while an interrupted one is still unwinding.
    """
    from omnigent.harnesses.antigravity_native import interrupt, rpc

    _seed_state(tmp_path)
    monkeypatch.setattr(interrupt, "resolve_language_server_port", lambda *_args, **_kw: _PORT)
    agy_status.entries = [_summary("RUNNING", _FRESH_INPUT_AT)]
    presses: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "CancelCascadeInvocation":
            presses.append(method)
            return httpx.Response(503, json={})
        assert method == "GetAllCascadeTrajectories"
        return httpx.Response(
            200,
            json={"trajectorySummaries": {_CONVERSATION_ID: _summary("RUNNING", _FRESH_INPUT_AT)}},
        )

    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(handle))
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda _port: "test-token")
    executor = _executor(tmp_path)

    async def _drive() -> bool:
        earlier = asyncio.create_task(_run(executor, "first task"))
        await poll_until_async(lambda: agy_status.reads >= 1, timeout_s=10)
        later = asyncio.create_task(_run(executor, "second task"))
        await poll_until_async(lambda: len(_injected(injected)) == 2, timeout_s=10)
        earlier.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await earlier
        stopped = await executor.interrupt_session("main")
        later.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await later
        return stopped

    assert asyncio.run(_drive()) is False
    assert presses == ["CancelCascadeInvocation"]


def test_stop_settles_a_turn_parked_on_a_permission_prompt(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unconfirmed stop settles the request but does not publish cancellation."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING")]
    # Count reads as the executor requests them, on the event loop. A read handed to
    # a worker thread just before the turn settles may only start after it; counting
    # started reads would mistake that straggler for polling that kept going.
    reads_requested: list[str] = []
    read_within = executor_mod._read_within

    async def _counting_read_within(
        read_until: float, read: Callable[..., object], *args: object, **kwargs: object
    ) -> object:
        reads_requested.append(getattr(read, "__name__", repr(read)))
        return await read_within(read_until, read, *args, **kwargs)

    monkeypatch.setattr(executor_mod, "_read_within", _counting_read_within)
    monkeypatch.setattr(executor_mod, "stop_running_agy_turn", lambda *_args, **_kwargs: None)
    executor = _executor(tmp_path)
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="sk")

    async def drive() -> tuple[int, TurnContext, int, int]:
        ctx = TurnContext(
            response_id="resp_1", event_queue=asyncio.Queue(), cancelled=asyncio.Event()
        )
        adapter._in_flight["resp_1"] = ctx
        request = asyncio.create_task(
            adapter.run_turn(CreateResponseRequest(model="test-agent", input="run the tests"), ctx)
        )
        await poll_until_async(lambda: agy_status.reads >= 2 or request.done(), timeout_s=10)
        assert not request.done()
        response = await asyncio.wait_for(adapter._handle_interrupt_event(), timeout=5)
        with pytest.raises(RuntimeError, match="did not confirm"):
            await asyncio.wait_for(request, timeout=5)
        reads_at_settle = len(reads_requested)
        await asyncio.sleep(0.05)
        return response.status_code, ctx, reads_at_settle, len(reads_requested)

    status_code, ctx, reads_at_settle, reads_later = asyncio.run(drive())
    assert status_code == 503
    assert not ctx.cancelled.is_set()
    assert len(_injected(injected)) == 1
    assert reads_later == reads_at_settle
    assert executor._turn_interrupt is None


@pytest.mark.parametrize("kind", ["missing", "placeholder", "no-port"])
def test_interrupt_unreachable_agy_returns_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Missing state, placeholder and missing port never claim an interrupt."""
    if kind != "missing":
        _seed_state(
            tmp_path,
            conversation_id=_PLACEHOLDER_ID if kind == "placeholder" else _CONVERSATION_ID,
        )
    calls: list[str] = []

    def resolve(conversation_id: str, **_kw: object) -> int | None:
        calls.append(conversation_id)
        return None

    monkeypatch.setattr(executor_mod, "resolve_language_server_port", resolve)
    assert asyncio.run(_executor(tmp_path).interrupt_session("main")) is False
    assert calls == ([_CONVERSATION_ID] if kind == "no-port" else [])


# ---------------------------------------------------------------------------
# model resolution helpers
# ---------------------------------------------------------------------------


def test_latest_requested_model_picks_latest_user_input() -> None:
    """
    ``_latest_requested_model`` returns the most recent USER_INPUT step's model.

    Echoing agy's CURRENT model means scanning for the LAST USER_INPUT step
    (a later turn may have switched models), not the first or the last step.
    """
    from omnigent.inner.antigravity_native_executor import _latest_requested_model

    assert _latest_requested_model(_steps_with_model(_ECHOED_MODEL)) == _ECHOED_MODEL


def test_latest_requested_model_none_when_absent() -> None:
    """
    ``_latest_requested_model`` returns ``None`` when no USER_INPUT model is present.

    An empty step list (first turn) or steps without a ``planModel`` must signal
    "nothing to echo" so the caller falls back to the recommended model.
    """
    from omnigent.inner.antigravity_native_executor import _latest_requested_model

    assert _latest_requested_model([]) is None
    assert (
        _latest_requested_model([{"stepIndex": 0, "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE"}])
        is None
    )


def test_latest_requested_model_falls_back_to_requested_model() -> None:
    """
    ``_latest_requested_model`` reads the legacy ``requestedModel.model`` shape.

    The live wire carries ``plannerConfig.planModel`` (a string), but a
    TUI-origin step may still use the older ``requestedModel.model`` dict shape.
    The executor must honor that fallback so such a turn's model still echoes.
    """
    from omnigent.inner.antigravity_native_executor import _latest_requested_model

    legacy_steps: list[dict[str, object]] = [
        {
            "stepIndex": 0,
            "type": "CORTEX_STEP_TYPE_USER_INPUT",
            "userInput": {
                "userConfig": {
                    "plannerConfig": {"requestedModel": {"model": "MODEL_PLACEHOLDER_M20"}}
                }
            },
        },
    ]
    assert _latest_requested_model(legacy_steps) == "MODEL_PLACEHOLDER_M20"


def test_recommended_model_picks_recommended_entry() -> None:
    """
    ``_recommended_model`` returns the ``recommended`` catalog entry's enum.

    The fallback model must be the one agy marks ``recommended`` so a first turn
    uses agy's own default rather than an arbitrary catalog entry.
    """
    from omnigent.inner.antigravity_native_executor import _recommended_model

    catalog: dict[str, object] = {
        "models": {
            "a": {"model": "MODEL_A", "recommended": False},
            "b": {"model": "MODEL_B", "recommended": True},
        }
    }
    assert _recommended_model(catalog) == "MODEL_B"


def test_recommended_model_none_when_absent() -> None:
    """
    ``_recommended_model`` returns ``None`` when no entry is recommended.

    A catalog with no ``recommended`` model (or a malformed one) must signal
    "no model" so the caller surfaces a clear error instead of guessing.
    """
    from omnigent.inner.antigravity_native_executor import _recommended_model

    assert _recommended_model({"models": {}}) is None
    assert _recommended_model({"models": {"a": {"model": "MODEL_A"}}}) is None
    assert _recommended_model({}) is None


# ---------------------------------------------------------------------------
# construction
# ---------------------------------------------------------------------------


def test_init_requires_bridge_dir_env_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Constructing without a bridge dir or env var raises ``RuntimeError``.

    The harness always spawns with ``HARNESS_ANTIGRAVITY_NATIVE_BRIDGE_DIR``
    set; a missing value means the runner wiring is broken, which must fail loud
    rather than read a bogus path.
    """
    monkeypatch.delenv("HARNESS_ANTIGRAVITY_NATIVE_BRIDGE_DIR", raising=False)
    with pytest.raises(RuntimeError, match="HARNESS_ANTIGRAVITY_NATIVE_BRIDGE_DIR"):
        AntigravityNativeExecutor()


# ---------------------------------------------------------------------------
# reasoning_effort validation (F-M5)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("effort", ["low", "medium", "high"])
def test_run_turn_valid_effort_is_accepted(
    tmp_path: Path, injected: dict[str, object], effort: str
) -> None:
    """
    A valid Antigravity effort level (low/medium/high) does not block delivery.

    agy's Gemini backend supports these three levels. A valid effort in the
    config must not surface as an error — the executor validates it and proceeds
    to inject the turn into the TUI.

    :param tmp_path: Bridge directory (injected by pytest).
    :param injected: Stub recording TUI injects.
    :param effort: One valid effort level to test.
    :returns: None.
    """
    from omnigent.inner.executor import ExecutorConfig

    _seed_state(tmp_path)

    async def _drive() -> list[ExecutorEvent]:
        return [
            event
            async for event in _executor(tmp_path).run_turn(
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                system_prompt="",
                config=ExecutorConfig(extra={"reasoning_effort": effort}),
            )
        ]

    events = asyncio.run(_drive())
    assert len(events) == 1
    assert isinstance(events[0], TurnComplete)


@pytest.mark.parametrize("bad_effort", ["xhigh", "max", "none", "minimal"])
def test_run_turn_unsupported_effort_surfaces_error(
    tmp_path: Path, injected: dict[str, object], bad_effort: str
) -> None:
    """
    An effort level unsupported by Antigravity/Gemini yields an ExecutorError.

    ``xhigh`` and ``max`` are OpenAI/Anthropic-only; ``none`` and ``minimal``
    are OpenAI-only. Passing them to an Antigravity turn should surface a
    clear non-retryable error so the caller does not silently ignore the
    mismatch.

    :param tmp_path: Bridge directory.
    :param injected: Stub recording TUI injects.
    :param bad_effort: An effort level that is invalid for Antigravity.
    :returns: None.
    """
    from omnigent.inner.executor import ExecutorConfig

    _seed_state(tmp_path)

    async def _drive() -> list[ExecutorEvent]:
        return [
            event
            async for event in _executor(tmp_path).run_turn(
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                system_prompt="",
                config=ExecutorConfig(extra={"reasoning_effort": bad_effort}),
            )
        ]

    events = asyncio.run(_drive())
    assert _injected(injected) == [], "delivery must not happen on bad effort"
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert bad_effort in events[0].message


# ---------------------------------------------------------------------------
# _content_to_text flattening
# ---------------------------------------------------------------------------


def test_content_to_text_handles_string_blocks_none_and_other(tmp_path: Path) -> None:
    """
    Flattening covers every content shape the executor may receive.

    A plain string passes through; ``input_text``/``text`` blocks join by newline
    while an unmaterializable image/file block contributes a visible
    could-not-load marker; ``None`` yields ``""``; any other shape falls back to
    a JSON encoding rather than crashing.
    """
    from omnigent.inner.antigravity_native_executor import _content_to_text

    assert _content_to_text("  hello  ", tmp_path) == "hello"
    assert (
        _content_to_text(
            [
                {"type": "input_text", "text": "a"},
                # malformed data URI (no comma) -> not materialized
                {"type": "input_image", "image_url": "data:image/png;base64"},
                {"type": "text", "text": "b"},
            ],
            tmp_path,
        )
        == "[Attachment attachment could not be loaded]\na\nb"
    )
    assert _content_to_text(None, tmp_path) == ""
    # Defensive fallback for an unexpected shape: encoded, not crashed.
    assert _content_to_text(123, tmp_path) == "123"


def test_existing_draft_failure_shows_terminal_recovery(
    tmp_path: Path, injected: dict[str, object]
) -> None:
    """A refused follow-up remains undelivered and explains how to recover."""
    _seed_state(tmp_path)
    injected["raise"] = AgyExistingDraftError(
        "agy's input box still holds an earlier draft; open the Terminal and clear it "
        "(or press Enter there to send it) before sending another message."
    )
    (event,) = asyncio.run(_run(_executor(tmp_path), "next message"))
    assert isinstance(event, ExecutorError)
    assert event.undelivered is True
    assert event.code == "antigravity_native_draft_left"
    assert event.title == "Earlier draft — open Terminal to clear or send"
    assert "open the Terminal and clear it (or press Enter there to send it)" in event.message


def test_run_turn_treats_a_path_as_a_prompt_not_an_agy_command(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A first message starting with a path is a prompt agy must run, not a command.

    No conversation exists yet, so agy's status cannot be read either.
    """
    _seed_state(tmp_path, conversation_id=_PLACEHOLDER_ID)
    agy_status.screens = [False]
    monkeypatch.setattr(executor_mod, "_TURN_START_TIMEOUT_S", 0.3)
    events = asyncio.run(_run(_executor(tmp_path), "/path/to/file is broken"))
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert "did not start a turn" in events[0].message


def test_interrupt_during_delivery_keeps_the_message_unsent(
    tmp_path: Path,
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A stop while the message is still being typed keeps it from being submitted.

    agy never got the message, so no RPC stop can be confirmed.
    """
    _seed_state(tmp_path)
    typing = threading.Event()
    release = threading.Event()
    stops: list[threading.Event | None] = []

    def _inject(_bridge_dir: Path, *, content: str, **kw: object) -> None:
        stop = kw.get("stop")
        stops.append(stop if isinstance(stop, threading.Event) else None)
        typing.set()
        assert release.wait(timeout=10)
        if isinstance(stop, threading.Event) and stop.is_set():
            raise executor_mod.AgyDeliveryStoppedError("stopped before the submit")

    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    executor = _executor(tmp_path)

    async def _drive() -> tuple[list[ExecutorEvent], bool]:
        turn = asyncio.create_task(_run(executor, "long task"))
        assert await asyncio.to_thread(typing.wait, 10)
        interrupt = asyncio.create_task(executor.interrupt_session("main"))
        await poll_until_async(lambda: stops[0] is not None and stops[0].is_set(), timeout_s=5)
        release.set()
        return await asyncio.wait_for(turn, timeout=5), await interrupt

    events, stopped = asyncio.run(_drive())
    assert stopped is False
    assert cancel_key == []
    assert agy_status.reads == 0
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert events[0].undelivered is True
    assert events[0].preserve_session is True


def test_cancelled_turn_stops_typing_its_message_before_it_unwinds(
    tmp_path: Path,
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A turn cancelled while its message is typed, as the runner's force-cancel does, never sends it.

    Cancelling the turn does not stop the thread typing into agy, so the turn sets the
    thread's stop and keeps agy's input until the thread has stopped.
    """
    _seed_state(tmp_path)
    typing = threading.Event()
    typed: list[str] = []

    def _inject(_bridge_dir: Path, *, content: str, **kw: object) -> None:
        stop = kw.get("stop")
        typing.set()
        # The bridge checks its stop before each submit key.
        if isinstance(stop, threading.Event) and stop.wait(timeout=2):
            typed.append("stopped")
            raise executor_mod.AgyDeliveryStoppedError("stopped before the submit")
        typed.append("submitted")

    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    executor = _executor(tmp_path)

    async def _drive() -> list[str]:
        turn = asyncio.create_task(_run(executor, "delete the build dir"))
        assert await asyncio.to_thread(typing.wait, 10)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
        return list(typed)

    assert asyncio.run(_drive()) == ["stopped"]
    assert agy_status.reads == 0


@pytest.mark.parametrize(
    "stopped_at", ["before-paste", "after-paste", "first-capture-after-paste"]
)
def test_interrupt_stops_a_steer_still_being_typed(
    tmp_path: Path,
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
    monkeypatch: pytest.MonkeyPatch,
    stopped_at: str,
) -> None:
    """
    A Stop keeps a steer still being typed into the running turn from being sent.

    The cancel key waits for the steer to stop typing, then stops agy's turn. A steer
    stopped before its paste is refused, so the runner runs it next. One stopped after
    the paste was typed is unconfirmed, so it is not run or typed again, even before agy
    draws it.
    """
    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING", _FRESH_INPUT_AT)]
    steering = threading.Event()
    steered: list[str] = []
    real_inject = executor_mod.inject_user_message_via_tui
    typing_stop: list[threading.Event] = []
    pasted = threading.Event()

    def _tmux(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        """agy runs a turn and has not drawn the pasted steer yet."""
        if "paste-buffer" in cmd:
            pasted.set()
        if "capture-pane" not in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if pasted.is_set() and not steering.is_set():
            # The first read after the paste is where Stop lands.
            steering.set()
            typing_stop[0].wait(timeout=2)
        running = f"{'─' * 60}\n>\n{'─' * 60}\nesc to cancel"
        return SimpleNamespace(returncode=0, stdout=running, stderr="")

    def _inject(bridge_dir: Path, *, content: str, **kw: object) -> None:
        if content != "also check the docs":
            return
        stop = kw.get("stop")
        assert isinstance(stop, threading.Event)
        if stopped_at == "first-capture-after-paste":
            typing_stop.append(stop)
            try:
                real_inject(bridge_dir, content=content, stop=stop, timeout_s=5.0)
            except executor_mod.AgyDeliveryStoppedError:
                steered.append("stopped")
                raise
            steered.append("submitted")
            return
        steering.set()
        if stop.wait(timeout=2):
            steered.append("stopped")
            if stopped_at == "after-paste":
                raise executor_mod.AgyDeliveryStoppedWithDraftError("left in the input box")
            raise executor_mod.AgyDeliveryStoppedError("stopped before the submit")
        steered.append("submitted")

    if stopped_at == "first-capture-after-paste":
        write_tmux_target(tmp_path, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
        monkeypatch.setattr("subprocess.run", _tmux)
    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    executor = _executor(tmp_path)

    async def _drive() -> tuple[object, bool, list[ExecutorEvent]]:
        turn = asyncio.create_task(_run(executor, "refactor the module"))
        await poll_until_async(lambda: agy_status.reads > 0, timeout_s=5)
        steer = asyncio.create_task(
            executor.enqueue_session_message("main", "also check the docs")
        )
        assert await asyncio.to_thread(steering.wait, 10)
        stopped = await executor.interrupt_session("main")
        (outcome,) = await asyncio.gather(steer, return_exceptions=True)
        return outcome, stopped, await asyncio.wait_for(turn, timeout=5)

    outcome, stopped, events = asyncio.run(_drive())
    assert steered == ["stopped"]
    if stopped_at == "before-paste":
        assert outcome is False
    else:
        assert isinstance(outcome, InjectionDeliveryAmbiguous)
    assert stopped is True
    assert len(cancel_key) == 1
    assert len(events) == 1
    assert isinstance(events[0], TurnCancelled)


def test_cancelled_turn_waits_for_inflight_steer_before_releasing_ownership(
    tmp_path: Path, agy_status: _AgyStatusScript, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A disconnect cannot release the turn while a steer still owns the terminal."""
    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING", _FRESH_INPUT_AT)]
    steering = threading.Event()
    release = threading.Event()
    writes: list[str] = []

    def _inject(_bridge_dir: Path, *, content: str, **kw: object) -> None:
        if content != "also check docs":
            return
        stop = kw["stop"]
        assert isinstance(stop, threading.Event)
        steering.set()
        assert release.wait(timeout=10)
        if stop.is_set():
            raise executor_mod.AgyDeliveryStoppedWithDraftError("left in the input box")
        writes.append("submit")

    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    executor = _executor(tmp_path)

    async def _drive() -> None:
        turn = asyncio.create_task(_run(executor, "refactor the module"))
        steer: asyncio.Task[bool] | None = None
        try:
            await poll_until_async(lambda: agy_status.reads > 0, timeout_s=5)
            steer = asyncio.create_task(
                executor.enqueue_session_message("main", "also check docs")
            )
            assert await asyncio.to_thread(steering.wait, 5)
            turn.cancel()
            await asyncio.sleep(0)
            turn.cancel()
            await asyncio.sleep(0)
            assert not turn.done()
            assert executor._turn_interrupt is not None
            assert executor._send_lock.locked()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(turn, timeout=5)
            with pytest.raises(InjectionDeliveryAmbiguous):
                await asyncio.wait_for(steer, timeout=5)
            assert executor._turn_interrupt is None
            assert not executor._send_lock.locked()
        finally:
            release.set()

    asyncio.run(_drive())
    assert writes == []


@pytest.mark.parametrize("disconnect", [False, True], ids=["connected", "disconnect"])
def test_interrupt_after_paste_leaves_draft_without_submitting(
    tmp_path: Path,
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
    monkeypatch: pytest.MonkeyPatch,
    disconnect: bool,
) -> None:
    """A slow pane probe cannot cause a late submit or escape delivery serialization."""
    _seed_state(tmp_path)
    write_tmux_target(tmp_path, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    monkeypatch.setattr(executor_mod, "_INTERRUPT_CONFIRM_TIMEOUT_S", 0.1)
    pasted = threading.Event()
    probing = threading.Event()
    release_probe = threading.Event()
    writes: list[list[str]] = []

    def _tmux(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        if "paste-buffer" in cmd:
            writes.append(cmd)
            pasted.set()
        elif "send-keys" in cmd:
            writes.append(cmd)
        if "capture-pane" in cmd:
            if pasted.is_set():
                probing.set()
                assert release_probe.wait(timeout=10)
                pane = "> delete the build dir\n? for shortcuts"
            else:
                pane = "> \n? for shortcuts"
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _tmux)
    executor = _executor(tmp_path)

    async def _drive() -> list[ExecutorEvent]:
        turn = asyncio.create_task(_run(executor, "delete the build dir"))
        try:
            assert await asyncio.to_thread(probing.wait, 5)
            assert await executor.interrupt_session_outcome("main") is InterruptOutcome.FAILED
            assert not turn.done()
            assert executor._send_lock.locked()
            assert executor._turn_interrupt is not None
            if disconnect:
                turn.cancel()
                await asyncio.sleep(0)
                turn.cancel()
                await asyncio.sleep(0)
                assert not turn.done()
                assert executor._send_lock.locked()
                assert executor._turn_interrupt is not None
            release_probe.set()
            if disconnect:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(turn, timeout=5)
                events: list[ExecutorEvent] = []
            else:
                events = await asyncio.wait_for(turn, timeout=5)
            assert not executor._send_lock.locked()
            assert executor._turn_interrupt is None
            count = len(writes)
            await asyncio.sleep(0.05)  # custom-lint: disable=sleep-then-assert -- late writes
            assert len(writes) == count
            return events
        finally:
            release_probe.set()

    events = asyncio.run(_drive())
    assert len(writes) == 1 and "paste-buffer" in writes[0]
    assert cancel_key == []
    assert agy_status.reads == 0
    if not disconnect:
        assert len(events) == 1
        assert isinstance(events[0], ExecutorError)
        assert events[0].message == (
            "Antigravity native turn did not finish: Stopped before sending. Your message "
            "is still in agy's input box; open the Terminal and clear it (or press Enter "
            "there to send it) before sending another message."
        )
        assert events[0].undelivered is False
        assert events[0].preserve_session is True
        assert events[0].code == "antigravity_native_draft_left"
        assert events[0].title == "Draft unsent — open Terminal to clear or send"


def test_interrupt_after_paste_with_a_menu_leaves_the_draft(
    tmp_path: Path,
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop after the paste submits nothing when a menu is drawn instead of the box."""
    _seed_state(tmp_path)
    write_tmux_target(tmp_path, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    typed: list[list[str]] = []
    fenced = threading.Event()

    def _tmux(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        if "capture-pane" in cmd:
            menu = "Run `npm test`?\n> 1. Yes\n  2. Yes, and don't ask again\n  4. No\n"
            return SimpleNamespace(returncode=0, stdout=menu, stderr="")
        if "send-keys" in cmd:
            typed.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _tmux)

    def _inject(_bridge_dir: Path, *, content: str, **kw: object) -> None:
        stop = kw.get("stop")
        assert isinstance(stop, threading.Event)
        fenced.set()
        if stop.wait(timeout=5):
            raise executor_mod.AgyDeliveryStoppedWithDraftError("left in the input box")
        raise AssertionError("the fenced delivery should not have submitted")

    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    executor = _executor(tmp_path)

    async def _drive() -> tuple[bool, list[ExecutorEvent]]:
        turn = asyncio.create_task(_run(executor, "run the tests"))
        assert await asyncio.to_thread(fenced.wait, 10)
        stopped = await executor.interrupt_session("main")
        return stopped, await asyncio.wait_for(turn, timeout=10)

    stopped, events = asyncio.run(_drive())

    # No submit key was typed into the menu, and no cascade was cancelled.
    assert typed == []
    assert cancel_key == []
    # The draft-left outcome stands: the turn failed, the stop is unconfirmed.
    assert stopped is False
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)


def test_steer_stopped_with_draft_is_not_submitted(
    tmp_path: Path,
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A steer stopped after its paste keeps its draft without submitting it."""
    _seed_state(tmp_path)
    # The turn keeps running until the stop, so the steer rides on its interrupt.
    agy_status.entries = [_summary("RUNNING", _FRESH_INPUT_AT)]
    steering = threading.Event()
    submitted: list[str] = []

    def _inject(_bridge_dir: Path, *, content: str, **kw: object) -> None:
        if content != "also check docs":
            return  # the initiating turn delivers normally
        stop = kw.get("stop")
        assert isinstance(stop, threading.Event)
        steering.set()
        if stop.wait(timeout=5):
            raise executor_mod.AgyDeliveryStoppedWithDraftError("left in the input box")
        submitted.append(content)

    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    executor = _executor(tmp_path)

    async def _drive() -> object:
        turn = asyncio.create_task(_run(executor, "refactor the module"))
        await poll_until_async(lambda: agy_status.reads > 0, timeout_s=5)
        steer = asyncio.create_task(executor.enqueue_session_message("main", "also check docs"))
        assert await asyncio.to_thread(steering.wait, 5)
        outcome, _ = await asyncio.gather(
            steer,
            executor.interrupt_session("main"),
            return_exceptions=True,
        )
        await asyncio.wait_for(turn, timeout=5)
        return outcome

    outcome = asyncio.run(_drive())

    assert submitted == []
    assert isinstance(outcome, InjectionDeliveryAmbiguous)
    # Only the steered turn's own cancellation RPC ran.
    assert len(cancel_key) == 1


def test_interrupt_without_a_running_turn_presses_nothing(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
) -> None:
    """
    An interrupt with no turn running here is a no-op, and the next turn still completes.

    The adapter also interrupts after a failed delivery; agy may then be running a
    turn typed into its TUI, which is the runner's to stop, not this executor's.
    """
    _seed_state(tmp_path)
    executor = _executor(tmp_path)
    assert asyncio.run(executor.interrupt_session("main")) is False
    agy_status.reads = 0
    events = asyncio.run(_run(executor, "next task"))
    assert cancel_key == []
    assert len(events) == 1
    assert isinstance(events[0], TurnComplete)


def test_interrupt_never_presses_the_key_over_a_message_being_typed(
    tmp_path: Path,
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An interrupt during delivery waits for the message to be typed, then stops agy.
    """
    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING", _FRESH_INPUT_AT)]
    typing = threading.Event()
    release = threading.Event()

    def _inject(_bridge_dir: Path, *, content: str, **_kw: object) -> None:
        typing.set()
        assert release.wait(timeout=10)

    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    executor = _executor(tmp_path)

    async def _drive() -> tuple[list[ExecutorEvent], bool]:
        turn = asyncio.create_task(_run(executor, "long task"))
        assert await asyncio.to_thread(typing.wait, 10)
        interrupt = asyncio.create_task(executor.interrupt_session("main"))
        await asyncio.sleep(0.2)
        assert cancel_key == [], "the cancel key was pressed while the message was typed"
        release.set()
        return await asyncio.wait_for(turn, timeout=10), await interrupt

    events, stopped = asyncio.run(_drive())
    assert stopped is True
    assert cancel_key == [tmp_path]
    assert isinstance(events[0], TurnCancelled)


def test_fenced_delivery_exception_is_retrieved_and_logged_as_unsent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """
    A Stop that fences a delivery mid-paste leaves no "never retrieved" task error.

    The turn is cancelled twice while the delivery thread is still typing, which drops the
    shield's own retrieval of the thread's stopped error. The error is still retrieved and
    logged as the expected "left unsent" outcome.
    """
    _seed_state(tmp_path)
    typing_started = threading.Event()

    def _inject(bridge_dir: Path, *, content: str, **kw: object) -> None:
        stop = kw.get("stop")
        assert isinstance(stop, threading.Event)
        typing_started.set()
        stop.wait(timeout=5)
        time.sleep(0.2)
        raise executor_mod.AgyDeliveryStoppedWithDraftError("left in the input box")

    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    executor = _executor(tmp_path)
    unretrieved: list[dict[str, object]] = []

    async def _drive() -> None:
        asyncio.get_running_loop().set_exception_handler(
            lambda _loop, context: unretrieved.append(context)
        )
        delivery = asyncio.create_task(executor._deliver("hello", stop=threading.Event()))
        assert await asyncio.to_thread(typing_started.wait, 5)
        delivery.cancel()
        await asyncio.sleep(0.05)
        delivery.cancel()
        with pytest.raises(asyncio.CancelledError):
            await delivery
        await asyncio.sleep(0.5)

    with caplog.at_level("INFO", logger=executor_mod._logger.name):
        asyncio.run(_drive())
        gc.collect()
    assert unretrieved == []
    assert any(
        "delivery stopped by an interrupt" in record.getMessage()
        and "left in the input box" in record.getMessage()
        for record in caplog.records
    )


def test_stop_fences_a_steer_waiting_for_the_send_lock(
    tmp_path: Path, agy_status: _AgyStatusScript, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A steer queued behind the terminal lock must not type after its turn is stopped."""
    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING", _FRESH_INPUT_AT)]
    typed: list[str] = []
    monkeypatch.setattr(
        executor_mod,
        "inject_user_message_via_tui",
        lambda _bridge_dir, *, content, **_kw: typed.append(content),
    )
    executor = _executor(tmp_path)

    async def _drive() -> None:
        turn = asyncio.create_task(_run(executor, "first"))
        await poll_until_async(lambda: agy_status.reads > 0, timeout_s=5)
        await executor._send_lock.acquire()
        try:
            steer = asyncio.create_task(executor.enqueue_session_message("main", "pending steer"))
            await asyncio.sleep(0)
            interrupt = asyncio.create_task(executor.interrupt_session("main"))
            await poll_until_async(
                lambda: (
                    executor._turn_interrupt is not None
                    and executor._turn_interrupt.typing_stop.is_set()
                ),
                timeout_s=5,
            )
        finally:
            executor._send_lock.release()
        assert await asyncio.wait_for(steer, timeout=5) is False
        await asyncio.wait_for(interrupt, timeout=5)
        await asyncio.wait_for(turn, timeout=5)

    asyncio.run(_drive())
    assert typed == ["first"]


def test_stop_after_initial_submit_keeps_delivery_ambiguous(
    tmp_path: Path, agy_status: _AgyStatusScript, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A submitted turn whose stop cannot be confirmed must not be retried as unsent."""
    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING", _FRESH_INPUT_AT)]
    submitted = threading.Event()
    stops: list[bool] = []

    def _inject(
        _bridge_dir: Path, *, content: str, stop: threading.Event, **_kwargs: object
    ) -> None:
        submitted.set()
        assert stop.wait(timeout=5)
        raise executor_mod.AgyDeliveryStoppedAfterSubmitError("submit may have landed")

    def _stop(*_args: object, **_kwargs: object) -> bool:
        stops.append(True)
        return False

    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    monkeypatch.setattr(executor_mod, "stop_running_agy_turn", _stop)
    executor = _executor(tmp_path)

    async def _drive() -> tuple[InterruptOutcome, list[ExecutorEvent]]:
        turn = asyncio.create_task(_run(executor, "first"))
        assert await asyncio.to_thread(submitted.wait, 5)
        outcome = await executor.interrupt_session_outcome("main")
        return outcome, await asyncio.wait_for(turn, timeout=5)

    outcome, events = asyncio.run(_drive())
    assert outcome is InterruptOutcome.FAILED
    assert stops == [True]
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert events[0].undelivered is False
    assert events[0].preserve_session is True


def test_stop_after_steer_submit_is_not_requeued(
    tmp_path: Path,
    agy_status: _AgyStatusScript,
    cancel_key: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interrupted steer that may have been submitted stays out of the queue."""
    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING", _FRESH_INPUT_AT)]
    submitted = threading.Event()

    def _inject(
        _bridge_dir: Path, *, content: str, stop: threading.Event, **_kwargs: object
    ) -> None:
        if content == "first":
            return
        submitted.set()
        assert stop.wait(timeout=5)
        raise executor_mod.AgyDeliveryStoppedAfterSubmitError("submit may have landed")

    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", _inject)
    executor = _executor(tmp_path)

    async def _drive() -> tuple[object, bool, list[ExecutorEvent]]:
        turn = asyncio.create_task(_run(executor, "first"))
        await poll_until_async(lambda: agy_status.reads > 0, timeout_s=5)
        steer = asyncio.create_task(executor.enqueue_session_message("main", "steer"))
        assert await asyncio.to_thread(submitted.wait, 5)
        stopped = await executor.interrupt_session("main")
        (outcome,) = await asyncio.gather(steer, return_exceptions=True)
        return outcome, stopped, await asyncio.wait_for(turn, timeout=5)

    outcome, stopped, events = asyncio.run(_drive())
    assert isinstance(outcome, InjectionDeliveryAmbiguous)
    assert "submit may have landed" in str(outcome)
    assert stopped is True
    assert cancel_key == [tmp_path]
    assert len(events) == 1
    assert isinstance(events[0], TurnCancelled)


def test_cancelled_turn_joins_bridge_state_read_before_releasing_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation cannot release the send lock while a delivery read is running."""
    _seed_state(tmp_path)
    reading = threading.Event()
    release = threading.Event()
    real_read = executor_mod.read_bridge_state
    typed: list[str] = []

    def _read(bridge_dir: Path) -> object:
        reading.set()
        assert release.wait(timeout=10)
        return real_read(bridge_dir)

    monkeypatch.setattr(executor_mod, "read_bridge_state", _read)
    monkeypatch.setattr(
        executor_mod,
        "inject_user_message_via_tui",
        lambda _bridge_dir, *, content, **_kw: typed.append(content),
    )
    executor = _executor(tmp_path)

    async def _drive() -> None:
        turn = asyncio.create_task(_run(executor, "first"))
        try:
            assert await asyncio.to_thread(reading.wait, 5)
            turn.cancel()
            await asyncio.sleep(0)
            turn.cancel()
            await asyncio.sleep(0)
            assert not turn.done()
            assert executor._turn_interrupt is not None
            assert executor._send_lock.locked()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(turn, timeout=5)
            assert executor._turn_interrupt is None
            assert not executor._send_lock.locked()
        finally:
            release.set()

    asyncio.run(_drive())
    assert typed == []


@pytest.mark.parametrize("source", ["steer", "terminal"])
def test_interrupt_cancels_latest_input_before_stop(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
) -> None:
    """A newer input already running when Stop is requested belongs to that stop."""
    from omnigent.harnesses.antigravity_native import interrupt, rpc

    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING")]
    clock = [_TYPED_AT]

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
            return clock[0]

    monkeypatch.setattr(executor_mod, "datetime", Clock)
    monkeypatch.setattr(executor_mod, "_TURN_POLL_INTERVAL_S", 10.0)
    monkeypatch.setattr(interrupt, "_STOP_POLL_INTERVAL_S", 0.0)
    monkeypatch.setattr(interrupt, "resolve_language_server_port", lambda *_a, **_k: _PORT)
    latest = (_TYPED_AT + timedelta(seconds=1)).isoformat()
    cancels: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/CancelCascadeInvocation"):
            cancels.append(json.loads(request.content)["cascadeId"])
            return httpx.Response(200, json={})
        status = "IDLE" if cancels else "RUNNING"
        return httpx.Response(
            200, json={"trajectorySummaries": {_CONVERSATION_ID: _summary(status, latest)}}
        )

    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(handle))
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda _port: "test-token")
    executor = _executor(tmp_path)

    async def drive() -> tuple[bool, list[ExecutorEvent]]:
        turn = asyncio.create_task(_run(executor, "first"))
        await poll_until_async(
            lambda: (
                executor._turn_interrupt is not None
                and executor._turn_interrupt.running_input_at is not None
            ),
            timeout_s=5,
        )
        if source == "steer":
            clock[0] = _TYPED_AT + timedelta(milliseconds=500)
            assert await executor.enqueue_session_message("main", "steer")
        clock[0] = _TYPED_AT + timedelta(seconds=2)
        stopped = await executor.interrupt_session("main")
        return stopped, await asyncio.wait_for(turn, 5)

    stopped, events = asyncio.run(drive())
    assert stopped
    assert cancels == [_CONVERSATION_ID]
    assert isinstance(events[0], TurnCancelled)


@pytest.mark.parametrize(
    ("same_executor", "expire_fence"),
    [(True, False), (False, False), (True, True)],
    ids=["same-executor", "other-executor", "stuck-same-executor"],
)
def test_timed_out_cancel_fences_later_delivery(
    tmp_path: Path,
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
    same_executor: bool,
    expire_fence: bool,
) -> None:
    """A cancel stalled in transport must settle before another message is typed."""
    from omnigent.harnesses.antigravity_native import bridge, interrupt, rpc

    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING")]
    monkeypatch.setattr(executor_mod, "_TURN_POLL_INTERVAL_S", 10.0)
    # The stop must reach the stalled cancel inside this budget, even on a busy runner.
    monkeypatch.setattr(executor_mod, "_INTERRUPT_CONFIRM_TIMEOUT_S", 1.0)
    if expire_fence:
        monkeypatch.setattr(executor_mod, "_CANCEL_FENCE_TIMEOUT_S", 0.1)
    monkeypatch.setattr(interrupt, "resolve_language_server_port", lambda *_a, **_k: _PORT)
    entered = threading.Event()
    release = threading.Event()
    typed: list[str] = []

    def inject(
        bridge_dir: Path,
        *,
        content: str,
        stop: threading.Event,
        fence_budget: bridge.AgyFenceWaitBudget,
    ) -> None:
        bridge._fenced_type_into_agy(
            bridge_dir,
            "socket",
            "send-keys",
            content,
            stop=stop,
            fence_budget=fence_budget,
        )

    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", inject)
    monkeypatch.setattr(bridge, "_type_into_agy", lambda _b, _s, *_args: typed.append(_args[-1]))

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/CancelCascadeInvocation"):
            entered.set()
            assert release.wait(5)
            return httpx.Response(200, json={})
        return httpx.Response(
            200, json={"trajectorySummaries": {_CONVERSATION_ID: _summary("RUNNING")}}
        )

    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(handle))
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda _port: "test-token")
    executor = _executor(tmp_path)
    next_executor = executor if same_executor else _executor(tmp_path)

    async def drive() -> None:
        turn = asyncio.create_task(_run(executor, "first"))
        later: asyncio.Task[tuple[ExecutorError | None, int]] | None = None
        try:
            await poll_until_async(
                lambda: (
                    executor._turn_interrupt is not None
                    and executor._turn_interrupt.running_cascade_id is not None
                ),
                timeout_s=5,
            )
            stopping = asyncio.create_task(executor.interrupt_session("main"))
            assert await asyncio.to_thread(entered.wait, 5)
            assert not await asyncio.wait_for(stopping, 2)
            later = asyncio.create_task(next_executor._deliver("later", stop=threading.Event()))
            if expire_fence:
                error, _ = await asyncio.wait_for(later, timeout=1)
                assert isinstance(error, ExecutorError)
                assert error.undelivered
            else:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(later), timeout=0.1)
                assert not later.done()
            assert typed == ["first"]
        finally:
            release.set()
            await asyncio.wait_for(turn, 5)
            if later is not None:
                await asyncio.wait_for(later, 5)
        assert typed == (["first"] if expire_fence else ["first", "later"])
        if expire_fence:
            error, _ = await asyncio.wait_for(
                executor._deliver("after", stop=threading.Event()), timeout=2
            )
            assert error is None
            assert typed == ["first", "after"]

    asyncio.run(drive())


def test_delivery_fails_undelivered_when_cancel_fence_stays_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stuck cross-process fence must never permit typing."""
    from filelock import FileLock

    from omnigent.harnesses.antigravity_native import bridge

    _seed_state(tmp_path)
    typed: list[str] = []
    monkeypatch.setattr(executor_mod, "_CANCEL_FENCE_TIMEOUT_S", 0.1, raising=False)

    def inject(
        bridge_dir: Path,
        *,
        content: str,
        stop: threading.Event,
        fence_budget: bridge.AgyFenceWaitBudget,
    ) -> None:
        bridge._fenced_type_into_agy(
            bridge_dir,
            "socket",
            "send-keys",
            content,
            stop=stop,
            fence_budget=fence_budget,
        )

    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", inject)
    monkeypatch.setattr(bridge, "_type_into_agy", lambda _b, _s, *_args: typed.append(_args[-1]))
    executor = _executor(tmp_path)
    with FileLock(str(tmp_path / "interrupt.lock")):
        error, _ = asyncio.run(executor._deliver("later", stop=threading.Event()))
    assert isinstance(error, ExecutorError)
    assert error.undelivered
    assert not typed


def test_stop_during_readiness_does_not_hold_the_cancel_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop can cancel agy while a delivery is still waiting for its terminal."""
    from omnigent.harnesses.antigravity_native import bridge, interrupt, rpc

    _seed_state(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    stop = threading.Event()
    typed: list[str] = []
    cancelled: list[str] = []

    def wait_for_terminal(*_args: object, **_kwargs: object) -> dict[str, str]:
        entered.set()
        assert release.wait(5)
        bridge._raise_if_stopped(stop)
        return {"socket_path": "/tmp/tmux.sock", "tmux_target": "main"}

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/CancelCascadeInvocation"):
            cancelled.append(json.loads(request.content)["cascadeId"])
            return httpx.Response(200, json={})
        status = "IDLE" if cancelled else "RUNNING"
        return httpx.Response(
            200, json={"trajectorySummaries": {_CONVERSATION_ID: _summary(status)}}
        )

    monkeypatch.setattr(bridge, "_wait_for_tmux_info", wait_for_terminal)
    monkeypatch.setattr(bridge, "_type_into_agy", lambda *_a, **_k: typed.append("key"))
    monkeypatch.setattr(interrupt, "resolve_language_server_port", lambda *_a, **_k: _PORT)
    monkeypatch.setattr(interrupt, "_STOP_POLL_INTERVAL_S", 0.0)
    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(handle))
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda _port: "test-token")
    executor = _executor(tmp_path)

    async def drive() -> None:
        delivery = asyncio.create_task(executor._deliver("later", stop=stop))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            stop.set()
            result = await asyncio.to_thread(
                interrupt.stop_running_agy_turn, tmp_path, deadline=time.monotonic() + 1
            )
            assert result == _CONVERSATION_ID
            assert cancelled == [_CONVERSATION_ID]
            assert not typed
        finally:
            release.set()
            with pytest.raises(bridge.AgyDeliveryStoppedError):
                await asyncio.wait_for(delivery, 5)
        assert not typed

    asyncio.run(drive())


def test_cancel_cannot_land_between_stop_check_and_submit_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shared fence covers the last stop check and the key send together."""
    from omnigent.harnesses.antigravity_native import bridge, interrupt, rpc

    _seed_state(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    sent: list[str] = []
    cancelled: list[str] = []
    errors: list[Exception] = []

    def send(*_args: object) -> None:
        entered.set()
        assert release.wait(5)
        sent.append("Enter")

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/CancelCascadeInvocation"):
            cancelled.append(json.loads(request.content)["cascadeId"])
            return httpx.Response(200, json={})
        status = "IDLE" if cancelled else "RUNNING"
        return httpx.Response(
            200, json={"trajectorySummaries": {_CONVERSATION_ID: _summary(status)}}
        )

    def submit() -> None:
        try:
            bridge._type_first_submit_key(
                tmp_path, "socket", "main", "Enter", stop=threading.Event()
            )
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setattr(bridge, "_type_into_agy", send)
    monkeypatch.setattr(interrupt, "resolve_language_server_port", lambda *_a, **_k: _PORT)
    monkeypatch.setattr(interrupt, "_STOP_POLL_INTERVAL_S", 0.0)
    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(handle))
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda _port: "test-token")
    worker = threading.Thread(target=submit)
    worker.start()
    try:
        assert entered.wait(5)
        result = interrupt.stop_running_agy_turn(tmp_path, deadline=time.monotonic() + 1)
        assert result is None
        assert not cancelled
    finally:
        release.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert not errors
    assert sent == ["Enter"]
    assert interrupt.stop_running_agy_turn(tmp_path, deadline=time.monotonic() + 1) == (
        _CONVERSATION_ID
    )
    assert cancelled == [_CONVERSATION_ID]


def test_readiness_time_does_not_spend_the_fence_wait_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Slow readiness cannot exhaust a fence budget when no lock was contended."""
    from omnigent.harnesses.antigravity_native import bridge

    _seed_state(tmp_path)
    clock = [time.monotonic()]
    typed: list[str] = []

    def readiness(*_args: object, **_kwargs: object) -> dict[str, str]:
        clock[0] += 60.0
        return {"socket_path": "socket", "tmux_target": "main"}

    def paste(
        bridge_dir: Path,
        socket_path: str,
        _target: str,
        *,
        content: str,
        stop: threading.Event,
        fence_budget: bridge.AgyFenceWaitBudget,
    ) -> None:
        bridge._fenced_type_into_agy(
            bridge_dir,
            socket_path,
            "send-keys",
            content,
            stop=stop,
            fence_budget=fence_budget,
        )

    monkeypatch.setattr(bridge, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(bridge, "_wait_for_tmux_info", readiness)
    monkeypatch.setattr(bridge, "_session_alive", lambda *_args: True)
    monkeypatch.setattr(bridge, "_wait_for_agy_prompt_ready", lambda *_a, **_k: None)
    monkeypatch.setattr(bridge, "_paste_and_submit", paste)
    monkeypatch.setattr(bridge, "_account_verification_rejected", lambda *_args: False)
    monkeypatch.setattr(bridge, "_type_into_agy", lambda _b, _s, *_args: typed.append(_args[-1]))
    executor = _executor(tmp_path)
    error, _ = asyncio.run(executor._deliver("message", stop=threading.Event()))
    assert error is None
    assert typed == ["message"]


@pytest.mark.parametrize("stage", ["before-paste", "draft", "submitted"])
def test_exhausted_key_fence_preserves_delivery_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """A fence timeout never types and preserves the message's last delivery stage."""
    from filelock import FileLock

    from omnigent.harnesses.antigravity_native import bridge

    _seed_state(tmp_path)
    typed: list[str] = []
    monkeypatch.setattr(bridge, "_type_into_agy", lambda *_args: typed.append("key"))
    error = {
        "before-paste": bridge.AgyMessageNotSentError,
        "draft": bridge.AgyDeliveryStoppedWithDraftError,
        "submitted": bridge.AgyDeliveryStoppedAfterSubmitError,
    }[stage]
    with FileLock(str(tmp_path / "interrupt.lock")):
        with pytest.raises(error) as raised:
            bridge._fenced_type_into_agy(
                tmp_path,
                "socket",
                "send-keys",
                "Enter",
                stop=threading.Event(),
                fence_budget=bridge.AgyFenceWaitBudget(0.05),
                draft=stage == "draft",
                submitted=stage == "submitted",
            )
    assert type(raised.value) is error
    assert not typed


def test_send_and_key_fences_share_one_wait_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Time spent on the send lock reduces the later key-fence allowance."""
    from omnigent.harnesses.antigravity_native import bridge

    clock = [100.0]
    typed: list[str] = []
    released: list[bool] = []
    monkeypatch.setattr(bridge, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    budget = bridge.AgyFenceWaitBudget(31.0)
    began = budget.start_wait()
    clock[0] += 20.0
    budget.charge_wait(began)
    clock[0] += 100.0  # readiness is not a lock wait

    class ContendedLock:
        def acquire(self) -> None:
            clock[0] += 11.0

        def release(self) -> None:
            released.append(True)

    monkeypatch.setattr(bridge, "agy_interrupt_lock", lambda *_a, **_k: ContendedLock())
    monkeypatch.setattr(bridge, "_type_into_agy", lambda *_args: typed.append("key"))
    with pytest.raises(bridge.AgyMessageNotSentError):
        bridge._fenced_type_into_agy(
            tmp_path,
            "socket",
            "send-keys",
            "Enter",
            stop=threading.Event(),
            fence_budget=budget,
        )
    assert budget.remaining_s == 0.0
    assert released == [True]
    assert not typed


def test_stop_requested_while_waiting_for_key_fence_types_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Stop received while waiting for the fence is rechecked before typing."""
    from filelock import FileLock

    from omnigent.harnesses.antigravity_native import bridge

    _seed_state(tmp_path)
    stop = threading.Event()
    waiting = threading.Event()
    typed: list[str] = []
    errors: list[Exception] = []
    original_lock = bridge.agy_interrupt_lock

    class SignallingLock:
        def __init__(self, bridge_dir: Path, timeout: float) -> None:
            self._lock = original_lock(bridge_dir, timeout=timeout)

        def acquire(self) -> None:
            waiting.set()
            self._lock.acquire()

        def release(self) -> None:
            self._lock.release()

    def submit() -> None:
        try:
            bridge._type_first_submit_key(tmp_path, "socket", "main", "Enter", stop=stop)
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setattr(bridge, "agy_interrupt_lock", SignallingLock)
    monkeypatch.setattr(bridge, "_type_into_agy", lambda *_args: typed.append("key"))
    with FileLock(str(tmp_path / "interrupt.lock")):
        worker = threading.Thread(target=submit)
        worker.start()
        assert waiting.wait(5)
        stop.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], bridge.AgyDeliveryStoppedError)
    assert not typed
