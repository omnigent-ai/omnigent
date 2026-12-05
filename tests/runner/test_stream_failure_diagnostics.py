"""Edge cases of the runner's composed harness stream-failure message.

When ``proxy_stream``'s harness stream dies mid-turn, the runner composes the
user-facing ``response.failed`` message from the real transport cause plus a
bounded live-terminal pane snapshot (a ``Last captured terminal output:``
block the web UI renders as diagnostics). These tests pin the composition's
edges at the runner's HTTP boundary (``POST /v1/sessions/{id}/events``):

- a cause-less exception keeps the plain headline (no dangling colon) while
  the pane snapshot still attaches;
- a blank pane snapshot attaches no diagnostics block;
- a pane read that raises never masks the failure event itself;
- an oversized pane snapshot is bounded by the shared trim budget;
- a drop caused by the runner's own required-terminal release reports that
  exit, while an exit recorded before the turn is not blamed for its drop;
- a pane Omnigent closed at its delivery timeout reports that timeout and the
  pane's output when the release severs the stream first, and the release
  waits for the turn's own error before it does.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.runner import create_runner_app, subagent_work
from omnigent.runner.resource_registry import TerminalExitEvent, TerminalLifecycle
from omnigent.server.schemas import CancelledEvent
from omnigent.spec.types import AgentSpec
from omnigent.terminals.registry import TerminalRegistry
from tests.runner.conftest import (
    _drain_session_event_queue,
    _FakeProcessManager,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.helpers import NullServerClient, make_test_terminal_instance

_CONV_ID = "ac1dbeef245985f541fd686eb2a32b73"
_AGENT_ID = "965906f5d9fb596610dda599a80faaee"


@pytest.fixture(autouse=True)
def _mock_harness_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "omnigent.runtime.workflow._build_openai_agents_sdk_spawn_env", lambda spec: {}
    )


class _StreamErrorHarnessClient(_ScriptedHarnessClient):
    """Harness client that emits its scripted frames, then drops mid-stream."""

    def __init__(
        self,
        sse_frames: list[str],
        *,
        cause: str,
        before_drop: Callable[[], None] | None = None,
        drop_at_exit: bool = False,
        error_type: type[Exception] | None = httpx.ReadError,
    ) -> None:
        super().__init__(sse_frames)
        self._cause = cause
        self._before_drop = before_drop
        self._drop_at_exit = drop_at_exit
        self._error_type = error_type

    def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
        """Return a context manager whose stream errors after the frames."""
        del method, url, timeout
        self.posted_bodies.append(json)
        frames = self._sse_frames
        cause = self._cause
        before_drop = self._before_drop
        drop_at_exit = self._drop_at_exit
        error_type = self._error_type

        class _ErrCtx:
            status_code = 200

            async def __aenter__(self) -> _StreamErrorHarnessClient._ErrHandle:
                return _StreamErrorHarnessClient._ErrHandle(
                    frames, cause, before_drop, drop_at_exit, error_type
                )

            async def __aexit__(self, *_: Any) -> None:
                if drop_at_exit:
                    if before_drop is not None:
                        before_drop()
                    if error_type is not None:
                        raise error_type(cause)

        return _ErrCtx()

    class _ErrHandle:
        """Stream handle that raises ``ReadError`` after yielding its frames."""

        status_code = 200

        def __init__(
            self,
            frames: list[str],
            cause: str,
            before_drop: Callable[[], None] | None,
            drop_at_exit: bool,
            error_type: type[Exception] | None,
        ) -> None:
            self._frames = frames
            self._cause = cause
            self._before_drop = before_drop
            self._drop_at_exit = drop_at_exit
            self._error_type = error_type

        async def aiter_text(self) -> AsyncIterator[str]:
            for frame in self._frames:
                yield frame
            if self._drop_at_exit:
                return
            # What severs the channel (e.g. the runner releasing the harness)
            # happens while the runner is parked on this read.
            if self._before_drop is not None:
                self._before_drop()
            if self._error_type is not None:
                raise self._error_type(self._cause)


def _make_app(
    *,
    cause: str = "",
    terminal_registry: TerminalRegistry | None = None,
    frames: list[str] | None = None,
    before_drop: Callable[[], None] | None = None,
    harness_client: _ScriptedHarnessClient | None = None,
    process_manager: _FakeProcessManager | None = None,
    drop_at_exit: bool = False,
    error_type: type[Exception] | None = httpx.ReadError,
) -> Any:
    """Build a runner app whose harness stream drops with *cause* mid-turn.

    :param harness_client: A scripted client to use instead of the dropping one.
    :param process_manager: A fake manager to wrap *harness_client* instead of a new one.
    """
    if harness_client is None:
        harness_client = _StreamErrorHarnessClient(
            frames
            if frames is not None
            else [
                _sse(
                    {
                        "type": "response.created",
                        "response": {
                            "id": "resp_drop",
                            "model": "plain-agent",
                            "created_at": 1,
                            "status": "in_progress",
                        },
                    }
                )
            ],
            cause=cause,
            before_drop=before_drop,
            drop_at_exit=drop_at_exit,
            error_type=error_type,
        )
    pm = process_manager or _FakeProcessManager(harness_client)
    spec = AgentSpec(spec_version=1, name="plain-agent")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    return create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
        terminal_registry=terminal_registry,
    )


def _register_terminal(registry: TerminalRegistry, conv_id: str, instance: Any) -> None:
    """Seed a live instance for *conv_id* (private-attr test convention, no tmux)."""
    registry._by_conversation.setdefault(conv_id, {})[("bash", "main")] = instance


async def _streamed_events(app: Any, conv_id: str) -> list[dict[str, Any]]:
    """Drive one streamed turn through the runner's HTTP boundary."""
    transport = httpx.ASGITransport(app=app)
    events: list[dict[str, Any]] = []
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        async with client.stream(
            "POST",
            f"/v1/sessions/{conv_id}/events?stream=true",
            json={
                "type": "message",
                "role": "user",
                "agent_id": _AGENT_ID,
                "model": "plain-agent",
                "content": [{"type": "input_text", "text": "hi"}],
                "harness": "openai-agents",
            },
        ) as resp:
            assert resp.status_code == 200, resp.status_code
            buf = ""
            with contextlib.suppress(Exception):
                async for chunk in resp.aiter_text():
                    buf += chunk
            for block in buf.split("\n\n"):
                for line in block.strip().splitlines():
                    line = line.strip()
                    if line.startswith("data:"):
                        with contextlib.suppress(json.JSONDecodeError):
                            events.append(json.loads(line[len("data:") :].strip()))
    return events


async def _failed_event_message(app: Any, conv_id: str) -> tuple[dict[str, Any], str]:
    """Drive one failing streamed turn; return (failed event, error message)."""
    events = await _streamed_events(app, conv_id)
    failed = [e for e in events if e.get("type") == "response.failed"]
    assert len(failed) == 1, f"expected exactly one response.failed event, got {events}"
    message = failed[0].get("error", {}).get("message", "")
    assert isinstance(message, str)
    return failed[0], message


@pytest.mark.asyncio
@pytest.mark.parametrize("response_id", [None, "resp_drop"])
async def test_stream_failure_logs_harness_and_response(
    response_id: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    """Failures identify their response only when the harness supplied one."""
    frames = (
        [_sse({"type": "response.created", "response": {"id": response_id}})]
        if response_id is not None
        else []
    )
    app = _make_app(cause="private transport detail", frames=frames)
    with caplog.at_level(logging.ERROR, logger="omnigent.runner.app"):
        failed, _ = await _failed_event_message(app, _CONV_ID)

    records = [
        r for r in caplog.records if getattr(r, "event_name", None) == "harness_stream_failed"
    ]
    assert len(records) == 1
    record = records[0]
    assert record.session_id == _CONV_ID
    assert record.attributes == {
        "harness": "openai-agents",
        "response_id": response_id,
        # Carried so the transport cause is groupable even when the exception
        # itself has no message.
        "exception_type": "ReadError",
    }
    assert record.exc_info is not None
    assert failed["error"]["code"] == "connection_error"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
@pytest.mark.parametrize("shape", ["owned", "foreign", "missing_id", "wrong_status", "wrong_kind"])
@pytest.mark.parametrize("drop_at_exit", [False, True], ids=["read", "close"])
async def test_terminal_outcome_survives_a_later_stream_read_error(
    outcome: str, shape: str, drop_at_exit: bool
) -> None:
    response = {
        "id": "resp_drop",
        "model": "plain-agent",
        "created_at": 1,
        "status": "in_progress",
    }
    terminal = {
        "type": f"response.{outcome}",
        "response": {
            **response,
            "id": "resp_other" if shape == "foreign" else "resp_drop",
            "status": outcome,
        },
    }
    if shape == "missing_id":
        terminal["response"].pop("id")
    elif shape == "wrong_status":
        terminal["response"]["status"] = "in_progress"
    elif shape == "wrong_kind":
        terminal["type"] = "response.in_progress"
    if outcome == "failed":
        terminal["error"] = {"code": "harness_error", "message": "Explicit harness failure"}
    app = _make_app(
        frames=[_sse({"type": "response.created", "response": response}), _sse(terminal)],
        cause="connection closed after terminal response",
        drop_at_exit=drop_at_exit,
    )
    _drain_session_event_queue(app.state.session_event_queues.get(_CONV_ID))

    events = await _streamed_events(app, _CONV_ID)
    failures = [event for event in events if event.get("type") == "response.failed"]
    queued = _drain_session_event_queue(app.state.session_event_queues.get(_CONV_ID))
    statuses = [event for event in queued if event.get("type") == "session.status"]
    failed_statuses = [event for event in statuses if event.get("status") == "failed"]
    if shape != "owned":
        assert failures[-1]["error"]["code"] == "connection_error"
        assert failed_statuses[-1]["error"]["code"] == "connection_error"
    elif outcome == "failed":
        assert [event["error"]["code"] for event in failures] == ["harness_error"]
        assert [status["error"]["code"] for status in failed_statuses] == ["harness_error"]
    else:
        assert failures == []
        assert failed_statuses == []
        assert len([event for event in statuses if event["status"] == "idle"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("drop_at_exit", [False, True], ids=["read", "close"])
@pytest.mark.parametrize("scenario", ["local_error", "newer_turn", "required_exit", "clean_exit"])
async def test_completed_stream_preserves_lifecycle_and_newer_turn_ownership(
    drop_at_exit: bool, scenario: str
) -> None:
    response = {"id": "resp_drop", "model": "plain-agent", "created_at": 1}

    def before_drop() -> None:
        if scenario == "newer_turn":
            app.state.live_response_id[_CONV_ID] = "resp_newer"
        elif scenario in {"required_exit", "clean_exit"}:
            exit_event = _required_terminal_exit(session_was_idle=False)
            if scenario == "clean_exit":
                exit_event = replace(
                    exit_event,
                    exit_status=0,
                    last_output="Resume this session with:\nclaude --resume synthetic-session",
                )
            app.state.session_resource_registry._terminal_exit_publisher(exit_event)

    app = _make_app(
        frames=[
            _sse({"type": "response.created", "response": {**response, "status": "in_progress"}}),
            _sse({"type": "response.completed", "response": {**response, "status": "completed"}}),
        ],
        cause="synthetic teardown error",
        before_drop=before_drop,
        drop_at_exit=drop_at_exit,
        error_type=RuntimeError if scenario == "local_error" else httpx.ReadError,
    )
    _drain_session_event_queue(app.state.session_event_queues.get(_CONV_ID))
    events = await _streamed_events(app, _CONV_ID)
    failures = [event for event in events if event.get("type") == "response.failed"]
    if scenario == "local_error":
        assert len(failures) == 1
        assert failures[0]["error"]["type"] == "RuntimeError"
    elif scenario == "required_exit":
        assert len(failures) == 1
        assert failures[0]["error"]["code"] == "required_terminal_exited"
    elif scenario == "clean_exit":
        assert failures == []
        assert len([event for event in events if event.get("type") == "response.cancelled"]) == 1
    else:
        assert failures == []
        assert app.state.live_response_id[_CONV_ID] == "resp_newer"
        queued = _drain_session_event_queue(app.state.session_event_queues.get(_CONV_ID))
        assert not any(
            event.get("type") == "session.status" and event.get("status") in {"idle", "failed"}
            for event in queued
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_phase", ["close", "dispatch_drain"])
@pytest.mark.parametrize("newer_owner", [False, True])
@pytest.mark.parametrize("clean_exit", [False, True])
@pytest.mark.parametrize("outcome", ["completed", "failed"])
async def test_normal_stream_close_preserves_terminal_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
    exit_phase: str,
    newer_owner: bool,
    clean_exit: bool,
    outcome: str,
) -> None:
    response = {"id": "resp_drop", "model": "plain-agent", "created_at": 1}
    frames = [
        _sse({"type": "response.created", "response": {**response, "status": "in_progress"}})
    ]
    stream_closed = asyncio.Event()

    def terminal_exited() -> None:
        if newer_owner:
            app.state.live_response_id[_CONV_ID] = "resp_newer"
        exit_event = _required_terminal_exit(session_was_idle=False)
        if clean_exit:
            exit_event = replace(
                exit_event,
                exit_status=0,
                last_output="Resume this session with:\nclaude --resume synthetic-session",
            )
        app.state.session_resource_registry._terminal_exit_publisher(exit_event)

    if exit_phase == "dispatch_drain":

        async def complete_dispatch(**kwargs: object) -> None:
            await stream_closed.wait()
            terminal_exited()

        monkeypatch.setattr("omnigent.runner.app._evaluate_policy_via_omnigent", complete_dispatch)
        frames.append(_sse({"type": "policy_evaluation.requested", "evaluation_id": "test-eval"}))
    frames.append(
        _sse(
            {
                "type": f"response.{outcome}",
                "response": {**response, "status": outcome},
                **(
                    {"error": {"code": "harness_error", "message": "Explicit harness failure"}}
                    if outcome == "failed"
                    else {}
                ),
            }
        )
    )
    app = _make_app(
        frames=frames,
        before_drop=stream_closed.set if exit_phase == "dispatch_drain" else terminal_exited,
        drop_at_exit=True,
        error_type=None,
    )
    _drain_session_event_queue(app.state.session_event_queues.get(_CONV_ID))

    await _streamed_events(app, _CONV_ID)
    queued = _drain_session_event_queue(app.state.session_event_queues.get(_CONV_ID))
    statuses = [event for event in queued if event.get("type") == "session.status"]
    assert statuses[-1]["status"] == ("idle" if clean_exit else "failed")
    if not clean_exit:
        assert statuses[-1]["error"]["code"] == "required_terminal_exited"
        assert (_CONV_ID in app.state.required_terminal_exit_errors) is newer_owner
    if newer_owner:
        assert app.state.live_response_id[_CONV_ID] == "resp_newer"
    else:
        assert _CONV_ID not in app.state.live_response_id
        assert _CONV_ID not in app.state.active_turns


@pytest.mark.asyncio
async def test_causeless_failure_names_the_exception_type_and_attaches_pane(
    tmp_path: Path,
) -> None:
    """An exception with empty text falls back to naming its type.

    The headline previously degraded to the bare sentence, so every messageless
    transport failure (httpx raises ``ReadError()`` with no text) collapsed into
    one indistinguishable signature. Naming the type keeps the original intent —
    never a dangling ``error: `` — while saying which transport failure it was.
    """
    registry = TerminalRegistry()
    instance = make_test_terminal_instance("bash", "main", tmp_path)
    instance._remember_pane_snapshot("Trust this folder?\n> ")
    _register_terminal(registry, _CONV_ID, instance)

    app = _make_app(cause="", terminal_registry=registry)
    _, message = await _failed_event_message(app, _CONV_ID)

    first_line = message.splitlines()[0]
    # No cause text, so the type stands in — never a dangling "error: ".
    assert first_line == "Harness stream connection error: ReadError", message
    # The live pane is still the most diagnostic thing available -- attached.
    assert "Last captured terminal output:" in message, message
    assert "Trust this folder?" in message, message


@pytest.mark.asyncio
async def test_blank_pane_snapshot_attaches_no_diagnostics_block(tmp_path: Path) -> None:
    """A whitespace-only pane adds no block; the cause still reaches the user."""
    registry = TerminalRegistry()
    instance = make_test_terminal_instance("bash", "main", tmp_path)
    instance._remember_pane_snapshot("   \n\t\n ")
    _register_terminal(registry, _CONV_ID, instance)

    app = _make_app(cause="ReadError(ClosedResourceError())", terminal_registry=registry)
    failed, message = await _failed_event_message(app, _CONV_ID)

    assert failed["error"].get("code") == "connection_error", failed
    assert "ReadError(ClosedResourceError())" in message, message
    assert "last captured" not in message.lower(), message


@pytest.mark.asyncio
async def test_pane_read_error_does_not_mask_the_failure_event(tmp_path: Path) -> None:
    """A raising pane read is swallowed; the failure event still carries the cause."""
    registry = TerminalRegistry()
    instance = make_test_terminal_instance("bash", "main", tmp_path)

    def _boom() -> str:
        raise RuntimeError("tmux went away")

    instance.last_pane_text = _boom  # type: ignore[method-assign]
    _register_terminal(registry, _CONV_ID, instance)

    app = _make_app(cause="stream dropped mid-turn", terminal_registry=registry)
    failed, message = await _failed_event_message(app, _CONV_ID)

    assert failed["error"].get("code") == "connection_error", failed
    assert "stream dropped mid-turn" in message, message
    assert "last captured" not in message.lower(), message


@pytest.mark.asyncio
async def test_oversized_pane_snapshot_is_bounded(tmp_path: Path) -> None:
    """A huge pane is trimmed to the shared diagnostics budget, tail preserved."""
    registry = TerminalRegistry()
    instance = make_test_terminal_instance("bash", "main", tmp_path)
    filler = "\n".join(f"line {i} " + "x" * 80 for i in range(200))
    instance._remember_pane_snapshot(filler + "\nfinal prompt line")
    _register_terminal(registry, _CONV_ID, instance)

    app = _make_app(cause="stream dropped mid-turn", terminal_registry=registry)
    _, message = await _failed_event_message(app, _CONV_ID)

    assert "Last captured terminal output:" in message, message
    _, _, pane_block = message.partition("Last captured terminal output:\n")
    assert pane_block.startswith("... omitted "), pane_block[:120]
    assert pane_block.endswith("final prompt line"), pane_block[-120:]
    # Bounded by the shared trim budget (40 lines / 4000 chars + marker slack).
    assert len(pane_block) <= 4100, len(pane_block)


def _required_terminal_exit(
    session_was_idle: bool,
    expected_close: bool = False,
    closed_outside_omnigent: bool = False,
    session_was_waiting: bool = False,
) -> TerminalExitEvent:
    """Build the exit the registry publishes when the session's Claude pane dies."""
    return TerminalExitEvent(
        session_id=_CONV_ID,
        terminal_id="terminal_claude_main",
        terminal_name="claude",
        session_key="main",
        lifecycle=TerminalLifecycle.REQUIRED,
        command="claude",
        args_count=2,
        cwd="/work",
        last_output="Waiting for the API key helper...\n",
        session_was_idle=session_was_idle,
        session_was_waiting=session_was_waiting,
        expected_close=expected_close,
        closed_outside_omnigent=closed_outside_omnigent,
    )


def _session_statuses(conv_id: str) -> list[dict[str, Any]]:
    """Drain and return every ``session.status`` event published for *conv_id*."""
    from omnigent.runner.app import _session_event_queues_ref

    queue = _session_event_queues_ref.get(conv_id)
    statuses: list[dict[str, Any]] = []
    while queue is not None and not queue.empty():
        item = queue.get_nowait()
        if isinstance(item, dict) and item.get("type") == "session.status":
            statuses.append(item)
    return statuses


def _failed_statuses(conv_id: str) -> list[dict[str, Any]]:
    """Drain and return the ``session.status: failed`` events published for *conv_id*."""
    from omnigent.runner.app import _session_event_queues_ref

    queue = _session_event_queues_ref.get(conv_id)
    statuses: list[dict[str, Any]] = []
    while queue is not None and not queue.empty():
        item = queue.get_nowait()
        if (
            isinstance(item, dict)
            and item.get("type") == "session.status"
            and item.get("status") == "failed"
        ):
            statuses.append(item)
    return statuses


@pytest.mark.asyncio
async def test_expected_close_of_the_pane_publishes_no_terminal_failure() -> None:
    """A pane Omnigent closed to fail its turn adds no terminal-exit failure.

    The delivery timeout's own error fails the turn. The exit that the reap
    causes must not publish a second ``session.status: failed``, which would
    show the person two failure banners and make the terminal exit the
    first error.
    """
    from omnigent.runner.app import _session_event_queues_ref

    _session_event_queues_ref.pop(_CONV_ID, None)
    app = _make_app(cause="unused")
    publish = app.state.session_resource_registry._terminal_exit_publisher
    try:
        publish(_required_terminal_exit(session_was_idle=False, expected_close=True))
        statuses = _failed_statuses(_CONV_ID)
    finally:
        _session_event_queues_ref.pop(_CONV_ID, None)

    assert statuses == []


@pytest.mark.asyncio
async def test_session_killed_outside_omnigent_names_that_cause() -> None:
    """A Claude session killed outside Omnigent fails with that cause, not a bare exit."""
    from omnigent.runner.app import _session_event_queues_ref
    from omnigent.runner.launch_failure import TERMINAL_CLOSED_OUTSIDE_OMNIGENT

    _session_event_queues_ref.pop(_CONV_ID, None)
    app = _make_app(cause="unused")
    publish = app.state.session_resource_registry._terminal_exit_publisher
    try:
        publish(
            replace(
                _required_terminal_exit(session_was_idle=False, closed_outside_omnigent=True),
                exit_status=-15,
                terminal_instance_id="b" * 32,
                lifecycle_context={"terminal_launch_id": "c" * 32},
            )
        )
        statuses = _failed_statuses(_CONV_ID)
    finally:
        _session_event_queues_ref.pop(_CONV_ID, None)

    assert len(statuses) == 1
    error = statuses[0]["error"]
    assert error["code"] == "required_terminal_exited"
    assert error["title"] == TERMINAL_CLOSED_OUTSIDE_OMNIGENT.title
    assert error["message"].startswith(TERMINAL_CLOSED_OUTSIDE_OMNIGENT.title)
    assert (
        statuses[0]["failure_context"]
        == error["failure_context"]
        == {
            "terminal_failure_context_version": 1,
            "terminal_failure_provenance": "required_terminal_exit_event",
            "terminal_failure_raw_exit_status": -15,
            "terminal_failure_instance_id": "b" * 32,
            "terminal_failure_launch_id": "c" * 32,
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("session_was_idle", [False, True])
@pytest.mark.parametrize("context_available", [False, True])
async def test_stream_drop_after_required_terminal_exit_reports_the_exit(
    session_was_idle: bool,
    context_available: bool,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A drop caused by the runner's own harness release names the terminal exit.

    When the pane dies mid-delivery, the terminal-exit handler releases the
    harness subprocess, which closes the client ``proxy_stream`` is reading and
    raises ``ReadError`` there. That surfaced as a generic connection error --
    the only failure a sub-agent whose pane never became ready ever showed, since
    a pane that never ran a turn exits with ``session_was_idle`` and the exit
    handler itself publishes nothing. The stream's failure must carry the exit's
    diagnostics instead, and the turn must still surface as failed exactly that way.
    """
    from omnigent.runner.app import _session_event_queues_ref

    if not context_available:

        def unavailable(value: object) -> dict[str, object]:
            raise ValueError("diagnostic-only failure")

        monkeypatch.setattr("omnigent.runner.app.terminal_failure_context", unavailable)
    # Earlier tests in this module publish to the same conversation's queue.
    _session_event_queues_ref.pop(_CONV_ID, None)
    publish: dict[str, Callable[[TerminalExitEvent], None]] = {}
    app = _make_app(
        cause="ReadError(ClosedResourceError())",
        before_drop=lambda: publish["exit"](
            replace(
                _required_terminal_exit(session_was_idle),
                exit_status=129,
                terminal_instance_id="b" * 32,
                lifecycle_context={"terminal_launch_id": "c" * 32},
            )
        ),
    )
    publish["exit"] = app.state.session_resource_registry._terminal_exit_publisher
    try:
        with caplog.at_level(logging.WARNING, logger="omnigent.runner.app"):
            failed, message = await _failed_event_message(app, _CONV_ID)
        statuses = _failed_statuses(_CONV_ID)
    finally:
        _session_event_queues_ref.pop(_CONV_ID, None)

    assert failed["error"]["code"] == "required_terminal_exited", failed
    assert "Required terminal exited unexpectedly" in message, message
    assert "Waiting for the API key helper" in message, message
    assert "Harness stream connection error" not in message, message
    assert statuses, "the turn must still surface as failed"
    assert {s["error"]["code"] for s in statuses} == {"required_terminal_exited"}, statuses
    context = {
        "terminal_failure_context_version": 1,
        "terminal_failure_provenance": "required_terminal_exit_event",
        "terminal_failure_raw_exit_status": 129,
        "terminal_failure_instance_id": "b" * 32,
        "terminal_failure_launch_id": "c" * 32,
    }
    if context_available:
        assert failed["error"]["failure_context"] == context
        assert all(status["failure_context"] == context for status in statuses)
    else:
        assert "failure_context" not in failed["error"]
        assert all("failure_context" not in status for status in statuses)
    assert any(status.get("response_id") == "resp_drop" for status in statuses)
    assert [
        r for r in caplog.records if getattr(r, "event_name", None) == "harness_stream_failed"
    ] == []
    ended = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "harness_stream_ended_by_terminal_exit"
    ]
    assert len(ended) == 1, caplog.text
    assert ended[0].attributes["exception_type"] == "ReadError"


@pytest.mark.asyncio
async def test_stream_drop_after_required_terminal_exit_during_a_background_agent_hold(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A pane that dies while its finished turn waits on a background agent settles idle.

    The server keeps ``waiting`` and the agent list until a status edge ends them,
    and once the pane is gone the exit handler is the only thing left to send one.
    The release that follows may still sever a stream, which must not turn this
    clean exit into a failure.
    """
    from omnigent.runner.app import _session_event_queues_ref

    _session_event_queues_ref.pop(_CONV_ID, None)
    publish: dict[str, Callable[[TerminalExitEvent], None]] = {}
    app = _make_app(
        cause="ReadError(ClosedResourceError())",
        before_drop=lambda: publish["exit"](
            _required_terminal_exit(session_was_idle=True, session_was_waiting=True)
        ),
    )
    publish["exit"] = app.state.session_resource_registry._terminal_exit_publisher
    try:
        with caplog.at_level(logging.WARNING, logger="omnigent.runner.app"):
            events = await _streamed_events(app, _CONV_ID)
        statuses = [s["status"] for s in _session_statuses(_CONV_ID)]
    finally:
        _session_event_queues_ref.pop(_CONV_ID, None)

    assert [e for e in events if e.get("type") == "response.failed"] == [], events
    assert "idle" in statuses, statuses
    assert "failed" not in statuses, statuses
    assert _CONV_ID not in app.state.required_terminal_exit_errors
    assert [
        r for r in caplog.records if getattr(r, "event_name", None) == "harness_stream_failed"
    ] == []


@pytest.mark.asyncio
async def test_stream_drop_after_an_expected_close_reports_the_delivery_timeout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A drop caused by releasing a pane Omnigent closed names that close, with the pane.

    The claude-native executor reaps a pane whose input box never rendered and
    then reports the readiness timeout. Releasing the harness subprocess 2 s
    after the exit could sever the stream before that report arrived, and the
    turn surfaced as ``connection_error`` / ``Harness stream connection error:
    ReadError`` with no pane: the launcher prompt that held the terminal was
    invisible to the person and to the failure's classification.
    """
    from omnigent.runner.app import _session_event_queues_ref

    _session_event_queues_ref.pop(_CONV_ID, None)
    publish: dict[str, Callable[[TerminalExitEvent], None]] = {}
    app = _make_app(
        cause="",
        before_drop=lambda: publish["exit"](
            _required_terminal_exit(session_was_idle=False, expected_close=True)
        ),
    )
    publish["exit"] = app.state.session_resource_registry._terminal_exit_publisher
    try:
        with caplog.at_level(logging.WARNING, logger="omnigent.runner.app"):
            failed, message = await _failed_event_message(app, _CONV_ID)
    finally:
        _session_event_queues_ref.pop(_CONV_ID, None)

    assert failed["error"]["code"] == "RuntimeError", failed
    assert message.startswith(
        "Claude Code terminal did not become ready before the message delivery timed out"
    ), message
    assert "Last captured terminal output:\nWaiting for the API key helper" in message, message
    assert "Harness stream connection error" not in message, message
    # Nothing reached the pane, so the server keeps the queued message.
    assert failed["error"]["undelivered"] is True, failed
    assert [
        r for r in caplog.records if getattr(r, "event_name", None) == "harness_stream_failed"
    ] == []


class _LateFailureHarnessClient(_ScriptedHarnessClient):
    """Harness client whose own failure frame arrives a moment after the pane exit."""

    def __init__(self, order: list[str], on_exit: Callable[[], None], delay_s: float) -> None:
        super().__init__([])
        self._order = order
        self._on_exit = on_exit
        self._delay_s = delay_s

    def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
        del method, url, timeout
        self.posted_bodies.append(json)
        order, on_exit, delay_s = self._order, self._on_exit, self._delay_s

        class _Ctx:
            status_code = 200

            async def __aenter__(self) -> _LateFailureHarnessClient._Handle:
                return _LateFailureHarnessClient._Handle(order, on_exit, delay_s)

            async def __aexit__(self, *_: Any) -> None:
                return None

        return _Ctx()

    class _Handle:
        status_code = 200

        def __init__(self, order: list[str], on_exit: Callable[[], None], delay_s: float) -> None:
            self._order, self._on_exit, self._delay_s = order, on_exit, delay_s

        async def aiter_text(self) -> AsyncIterator[str]:
            yield _sse({"type": "response.created", "response": {"id": "resp_late"}})
            self._on_exit()
            # The executor is still composing its readiness error after the reap.
            await asyncio.sleep(self._delay_s)
            self._order.append("failure_frame")
            yield _sse(
                {
                    "type": "response.failed",
                    "response": {"id": "resp_late", "status": "failed"},
                    "error": {"code": "RuntimeError", "message": "inner executor error: late"},
                }
            )


@pytest.mark.asyncio
async def test_expected_close_release_waits_for_the_turns_own_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The harness is released only once the turn's own failure has been streamed.

    The plain terminal-exit grace is short; a pane Omnigent closed itself waits
    longer, so the executor's readiness error, not the release, ends the stream.
    """
    from omnigent.runner import app as runner_app
    from omnigent.runner.app import _session_event_queues_ref

    monkeypatch.setattr(runner_app, "_TERMINAL_EXIT_RELEASE_GRACE_S", 0.01)
    monkeypatch.setattr(runner_app, "_EXPECTED_CLOSE_RELEASE_GRACE_S", 5.0, raising=False)
    _session_event_queues_ref.pop(_CONV_ID, None)
    order: list[str] = []
    publish: dict[str, Callable[[TerminalExitEvent], None]] = {}
    client = _LateFailureHarnessClient(
        order,
        on_exit=lambda: publish["exit"](
            _required_terminal_exit(session_was_idle=False, expected_close=True)
        ),
        delay_s=0.3,
    )
    pm = _FakeProcessManager(client)
    original_release = pm.release

    async def _release(conversation_id: str, *args: Any, **kwargs: Any) -> Any:
        order.append("release")
        return await original_release(conversation_id, *args, **kwargs)

    pm.release = _release  # type: ignore[method-assign]
    app = _make_app(harness_client=client, process_manager=pm)
    publish["exit"] = app.state.session_resource_registry._terminal_exit_publisher
    try:
        events = await _streamed_events(app, _CONV_ID)
        for _ in range(100):
            if "release" in order:
                break
            await asyncio.sleep(0.02)
    finally:
        _session_event_queues_ref.pop(_CONV_ID, None)

    failed = [e for e in events if e.get("type") == "response.failed"]
    assert [e["error"]["message"] for e in failed] == ["inner executor error: late"], events
    assert order == ["failure_frame", "release"], order


class _StalledHarnessClient(_ScriptedHarnessClient):
    """Harness client that never reports its failure; the stream ends only when released."""

    def __init__(self, on_exit: Callable[[], None]) -> None:
        super().__init__([])
        self._on_exit = on_exit
        self.released = asyncio.Event()

    def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
        del method, url, timeout
        self.posted_bodies.append(json)
        on_exit, released = self._on_exit, self.released

        class _Ctx:
            status_code = 200

            async def __aenter__(self) -> _StalledHarnessClient._Handle:
                return _StalledHarnessClient._Handle(on_exit, released)

            async def __aexit__(self, *_: Any) -> None:
                return None

        return _Ctx()

    class _Handle:
        status_code = 200

        def __init__(self, on_exit: Callable[[], None], released: asyncio.Event) -> None:
            self._on_exit, self._released = on_exit, released

        async def aiter_text(self) -> AsyncIterator[str]:
            yield _sse({"type": "response.created", "response": {"id": "resp_stalled"}})
            self._on_exit()
            # The executor never composes its error; only the release ends the read.
            await self._released.wait()
            raise httpx.ReadError("")


@pytest.mark.asyncio
async def test_expected_close_release_is_bounded_when_the_executor_never_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled executor does not hold the harness past the expected-close grace.

    When no failure frame ever arrives, the grace expires, the release severs
    the stream, and the drop reports the closed pane as undelivered.
    """
    from omnigent.runner import app as runner_app
    from omnigent.runner.app import _session_event_queues_ref

    monkeypatch.setattr(runner_app, "_EXPECTED_CLOSE_RELEASE_GRACE_S", 0.2)
    _session_event_queues_ref.pop(_CONV_ID, None)
    publish: dict[str, Callable[[TerminalExitEvent], None]] = {}
    client = _StalledHarnessClient(
        on_exit=lambda: publish["exit"](
            _required_terminal_exit(session_was_idle=False, expected_close=True)
        )
    )
    pm = _FakeProcessManager(client)
    original_release = pm.release

    async def _release(conversation_id: str, *args: Any, **kwargs: Any) -> Any:
        await original_release(conversation_id, *args, **kwargs)
        client.released.set()

    pm.release = _release  # type: ignore[method-assign]
    app = _make_app(harness_client=client, process_manager=pm)
    publish["exit"] = app.state.session_resource_registry._terminal_exit_publisher
    try:
        failed, message = await asyncio.wait_for(_failed_event_message(app, _CONV_ID), 10.0)
    finally:
        _session_event_queues_ref.pop(_CONV_ID, None)

    assert pm.released == [_CONV_ID], pm.release_calls
    assert failed["error"]["code"] == "RuntimeError", failed
    assert failed["error"]["undelivered"] is True, failed
    assert "did not become ready before the message delivery timed out" in message, message


@pytest.mark.asyncio
@pytest.mark.parametrize("voluntary", [False, True])
async def test_earlier_terminal_exit_does_not_relabel_a_later_stream_drop(
    voluntary: bool,
) -> None:
    """An exit recorded before the turn started is not blamed for its drop."""
    from omnigent.runner.app import _session_event_queues_ref

    app = _make_app(cause="stream dropped mid-turn")
    exit_event = _required_terminal_exit(True)
    if voluntary:
        exit_event = replace(
            exit_event,
            exit_status=0,
            last_output="Resume this session with:\nclaude --resume earlier-session",
        )
    app.state.session_resource_registry._terminal_exit_publisher(exit_event)
    try:
        failed, message = await _failed_event_message(app, _CONV_ID)
    finally:
        _session_event_queues_ref.pop(_CONV_ID, None)

    assert failed["error"]["code"] == "connection_error", failed
    assert "stream dropped mid-turn" in message, message


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_name", ["claude", "qwen", "antigravity"])
@pytest.mark.parametrize("tracked_child", [False, True])
@pytest.mark.parametrize("response_created", [False, True])
async def test_clean_terminal_exit_cancels_its_live_stream(
    terminal_name: str, tracked_child: bool, response_created: bool
) -> None:
    """Releasing a voluntarily exited pane must not turn its stream into a failure."""
    from omnigent.runner.app import _session_event_queues_ref

    _session_event_queues_ref.pop(_CONV_ID, None)
    publish: dict[str, Callable[[TerminalExitEvent], None]] = {}
    exit_event = replace(
        _required_terminal_exit(session_was_idle=False),
        terminal_name=terminal_name,
        terminal_id=f"terminal_{terminal_name}_main",
        exit_status=0,
        last_output=(
            "Resume this session with:\nclaude --resume synthetic-session"
            if terminal_name == "claude"
            else "Goodbye!"
        ),
    )
    app = _make_app(
        cause="stream closed by harness release",
        frames=None if response_created else [],
        before_drop=lambda: publish["exit"](exit_event),
    )
    publish["exit"] = app.state.session_resource_registry._terminal_exit_publisher
    work = None
    if tracked_child:
        work = subagent_work.register_subagent_work(
            parent_session_id="synthetic-parent",
            child_session_id=_CONV_ID,
            agent="worker",
            title="worker",
        )
        subagent_work._session_inboxes_ref["synthetic-parent"] = asyncio.Queue()
    try:
        events = await _streamed_events(app, _CONV_ID)
        statuses = _failed_statuses(_CONV_ID)
    finally:
        _session_event_queues_ref.pop(_CONV_ID, None)
        subagent_work.unregister_subagent_work(_CONV_ID)
        subagent_work._session_inboxes_ref.pop("synthetic-parent", None)

    assert [event for event in events if event.get("type") == "response.failed"] == []
    cancelled = [event for event in events if event.get("type") == "response.cancelled"]
    assert len(cancelled) == int(response_created)
    if response_created:
        response = CancelledEvent.model_validate(cancelled[0]).response
        assert response.id == "resp_drop"
        assert response.status == "cancelled"
        assert response.model == "plain-agent"
        assert response.created_at == 1
    assert statuses == []
    assert _CONV_ID not in app.state.live_response_id
    assert _CONV_ID not in app.state.required_terminal_exit_errors
    if work is not None:
        assert work.status == "cancelled"
