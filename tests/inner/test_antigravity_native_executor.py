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
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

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


def _summary(status: str, user_input_at: str = _STALE_INPUT_AT) -> dict[str, object]:
    """
    Build agy's cascade summary as ``GetAllCascadeTrajectories`` reports it.

    :param status: Run status suffix, e.g. ``"RUNNING"`` or ``"IDLE"``.
    :param user_input_at: The summary's ``lastUserInputTime``.
    :returns: One ``trajectorySummaries`` entry.
    """
    return {
        "status": f"CASCADE_RUN_STATUS_{status}",
        "lastUserInputTime": user_input_at,
        "trajectoryType": "CORTEX_TRAJECTORY_TYPE_CASCADE",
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
    """

    entries: list[dict[str, object] | Exception] = field(
        default_factory=lambda: [_summary("RUNNING"), _summary("IDLE")]
    )
    reads: int = 0
    alive: bool = True
    screens: list[bool | None] = field(default_factory=lambda: [None])
    screen_reads: int = 0
    before_read: Callable[[int], None] | None = None
    read_timeouts: list[float | None] = field(default_factory=list)
    cascade_id: str = _CONVERSATION_ID
    other_summaries: dict[str, dict[str, object]] = field(default_factory=dict)


@pytest.fixture
def agy_status(monkeypatch: pytest.MonkeyPatch) -> _AgyStatusScript:
    """
    Script agy's run status over connect-RPC, by default a turn agy ran and finished.

    :param monkeypatch: pytest monkeypatch fixture.
    :returns: The script; tests replace ``entries`` before driving a turn.
    """
    script = _AgyStatusScript()

    def _summaries(port: int, *, timeout_s: float | None = None) -> dict[str, object]:
        assert port == _PORT
        script.read_timeouts.append(timeout_s)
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
        lambda conversation_id, **_kwargs: _PORT if conversation_id == _CONVERSATION_ID else None,
    )
    monkeypatch.setattr(executor_mod, "get_all_cascade_trajectories", _summaries)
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
    open until its budget and then fails as unconfirmed. A message agy never started
    still fails with a distinct start-timeout error.
    """
    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING" if started else "IDLE")]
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


def test_run_turn_keeps_an_observed_idle_when_agy_exits(
    tmp_path: Path,
    injected: dict[str, object],
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A terminal teardown after agy reports idle does not turn completion into failure."""
    _seed_state(tmp_path)
    agy_status.entries = [
        _summary("RUNNING"),
        _summary("IDLE", _FRESH_INPUT_AT),
        httpx.ConnectError("connection refused"),
    ]
    agy_status.alive = False
    monkeypatch.setattr(executor_mod, "_TURN_POLL_INTERVAL_S", 0.0)

    events = asyncio.run(_run(_executor(tmp_path), "edit the file"))

    assert agy_status.reads == 3
    assert len(_injected(injected)) == 1
    assert len(events) == 1
    assert isinstance(events[0], TurnComplete)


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
    agy_status.entries = [_summary("IDLE")]
    agy_status.screens = [False]
    monkeypatch.setattr(executor_mod, "_TURN_START_TIMEOUT_S", 0.3)
    events = asyncio.run(_run(_executor(tmp_path), "summarize the repo"))
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert "did not start a turn" in events[0].message


@pytest.mark.parametrize(
    ("text", "conversation_id", "entries", "reads"),
    [
        # agy clears the screen; the reader has not moved to the new conversation yet.
        ("/clear", _CONVERSATION_ID, [_summary("IDLE")], 3),
        # A picker replaces agy's input box until the user closes it.
        ("/model", _CONVERSATION_ID, [_summary("IDLE")], 3),
        # A first message that mints no conversation leaves the placeholder.
        ("/help", _PLACEHOLDER_ID, [_summary("IDLE")], 0),
        # A side question is answered outside the conversation agy's status covers.
        ("/btw what changed?", _CONVERSATION_ID, [_summary("IDLE")], 3),
        # A skill also resolves as ``/name``, but runs a turn agy finishes.
        (
            "/review the diff",
            _CONVERSATION_ID,
            [_summary("IDLE"), _summary("IDLE"), _summary("RUNNING"), _summary("IDLE")],
            5,
        ),
    ],
    ids=["clear", "model-picker", "help-first-turn", "side-question", "skill-runs-a-turn"],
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
    monkeypatch.setattr(executor_mod, "_turn_wait_budget_s", lambda: 100.0)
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


def test_run_turn_stays_open_while_a_steer_is_typed(
    tmp_path: Path,
    agy_status: _AgyStatusScript,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A steer typed into the running turn holds it open, and the turn completes once.

    agy can read idle for a moment while Alt+M sends a steer; ending the turn there
    would report it done before agy starts the steered work.
    """
    _seed_state(tmp_path)
    agy_status.entries = [_summary("RUNNING"), _summary("IDLE")]
    steer_typing = threading.Event()
    release_steer = threading.Event()

    def _before_read(index: int) -> None:
        if index == 1:
            # Reads 1-3 are idle while the steer is still being typed.
            assert steer_typing.wait(timeout=10)
        elif index == 4:
            release_steer.set()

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
        steered = await executor.enqueue_session_message("main", "also update the docs")
        return await turn, steered

    events, steered = asyncio.run(_drive())
    assert steered is True
    # Idle counts only after the steer is typed: reads 4 and 5 at the earliest.
    assert agy_status.reads >= 6
    assert len(events) == 1
    assert isinstance(events[0], TurnComplete)


@pytest.mark.parametrize(
    ("watchdog_s", "budget_s"),
    [(3600.0, 3000.0), (300.0, 240.0), (30.0, 0.0), (0.0, 3000.0)],
    ids=["default", "lowered", "below-margin", "disabled"],
)
def test_turn_wait_budget_stays_under_the_harness_idle_watchdog(
    monkeypatch: pytest.MonkeyPatch, watchdog_s: float, budget_s: float
) -> None:
    """
    The turn wait ends before the idle watchdog, which would replay and re-type the turn.
    """
    monkeypatch.setattr(_scaffold, "_TURN_IDLE_TIMEOUT_S", watchdog_s)
    assert executor_mod._turn_wait_budget_s() == budget_s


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
# interrupt_session (agy's RPC cancellation)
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
    from omnigent.harnesses.antigravity_native import rpc

    _seed_state(tmp_path)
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
    monkeypatch.setattr(executor_mod, "_INTERRUPT_CONFIRM_TIMEOUT_S", 0.3)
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
    monkeypatch.setattr(executor_mod, "_TURN_POLL_INTERVAL_S", 1.0)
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


# ---------------------------------------------------------------------------
# run_turn — a Stop after the paste leaves the draft in agy's composer
# ---------------------------------------------------------------------------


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
        assert events[0].title == "Stopped before sending — open Terminal to clear or send"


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
    monkeypatch.setattr(executor_mod, "_INTERRUPT_CONFIRM_TIMEOUT_S", 0.4)
    executor = _executor(tmp_path)

    async def _drive() -> tuple[list[ExecutorEvent], bool]:
        turn = asyncio.create_task(_run(executor, "long task"))
        await poll_until_async(lambda: agy_status.reads >= 1 or turn.done(), timeout_s=10)
        stopped = await executor.interrupt_session("main")
        return await asyncio.wait_for(turn, timeout=5), stopped

    events, stopped = asyncio.run(_drive())
    assert stopped is starts
    assert calls.count("CancelCascadeInvocation") == int(starts)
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
    from omnigent.harnesses.antigravity_native import rpc

    _seed_state(tmp_path)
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
