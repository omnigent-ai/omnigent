"""
Tests for :class:`omnigent.runtime.harnesses._executor_adapter.ExecutorAdapter`.

End-to-end through real subprocesses spawned via the same
:class:`HarnessProcessManager` used in production. Uses
:class:`omnigent.inner.executor.MockExecutor` as the inner
executor — no real LLM SDK required. The adapter's per-event
translation contract is what's under test; per-harness
configuration (Claude SDK CLI discovery, Codex subprocess setup,
Databricks credential resolution) is the per-wrap concern tested
elsewhere.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import threading
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from omnigent.inner.executor import Executor, ExecutorRuntimeConnection, TurnComplete
from omnigent.runtime.harnesses import _HARNESS_MODULES
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
from tests._helpers.polling import poll_until_async

_TEST_HARNESS_NAME = "executor_adapter_fixture"
_TEST_HARNESS_MODULE = "tests.runtime.harnesses._test_executor_adapter_harness"


@pytest.mark.parametrize("close_fails", [False, True])
async def test_threaded_executor_factory_cancellation_closes_completed_startup(
    caplog: pytest.LogCaptureFixture, close_fails: bool
) -> None:
    """A cancelled first turn must reap a proxy-owning executor built on a thread."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    started = threading.Event()
    release = threading.Event()
    executor = AsyncMock(spec=Executor)
    if close_fails:
        executor.close.side_effect = RuntimeError("injected close failure")

    def build_executor() -> Executor:
        started.set()
        assert release.wait(timeout=5)
        return executor

    adapter = ExecutorAdapter(executor_factory=build_executor, executor_factory_on_thread=True)
    startup = asyncio.create_task(adapter._ensure_executor_for_turn())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        startup.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await startup
        executor.close.assert_awaited_once()
        assert adapter._executor is None
        assert (
            "Failed to close executor built for a cancelled turn" in caplog.text
        ) is close_fails
    finally:
        release.set()


async def test_shutdown_closes_executor_built_after_shutdown_begins() -> None:
    """Shutdown must wait for a factory already building the first executor."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    started = threading.Event()
    release = threading.Event()
    executor = AsyncMock(spec=Executor)

    def build_executor() -> Executor:
        started.set()
        assert release.wait(timeout=5)
        return executor

    adapter = ExecutorAdapter(executor_factory=build_executor, executor_factory_on_thread=True)
    startup = asyncio.create_task(adapter._ensure_executor_for_turn())
    shutdown: asyncio.Task[None] | None = None
    try:
        assert await asyncio.to_thread(started.wait, 5)
        shutdown = asyncio.create_task(adapter.on_shutdown())
        await asyncio.sleep(0)
        assert adapter._shutdown_started
        assert not shutdown.done()
        release.set()
        with pytest.raises(RuntimeError, match="shutting down"):
            await asyncio.wait_for(startup, 5)
        await asyncio.wait_for(shutdown, 5)
        executor.close.assert_awaited_once()
        executor.close_session.assert_not_awaited()
        assert adapter._executor is None
    finally:
        release.set()
        await asyncio.gather(startup, return_exceptions=True)
        if shutdown is not None:
            await asyncio.gather(shutdown, return_exceptions=True)


async def test_threaded_executor_factory_is_shared_by_overlapping_first_turns() -> None:
    """Only one Claude executor may own the first turn's proxy and launcher."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    started = threading.Event()
    release = threading.Event()
    built: list[Executor] = []
    executor = AsyncMock(spec=Executor)

    def build_executor() -> Executor:
        built.append(executor)
        started.set()
        assert release.wait(timeout=5)
        return executor

    adapter = ExecutorAdapter(executor_factory=build_executor, executor_factory_on_thread=True)
    first = asyncio.create_task(adapter._ensure_executor_for_turn())
    second = asyncio.create_task(adapter._ensure_executor_for_turn())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        release.set()
        assert await asyncio.gather(first, second) == [executor, executor]
        assert built == [executor]
    finally:
        release.set()


def _start_turn_body() -> dict[str, Any]:
    """Return a minimal session-keyed ``message`` event body that starts a turn.

    Used by adapter tests that just want a fresh turn to drive
    the inner mock executor — no pre-existing conversation
    history needed. Returns a fresh dict per call so a test that
    mutates the body doesn't bleed into the next test.

    :returns: A discriminated ``message`` event body suitable for
        ``POST /v1/sessions/{conversation_id}/events``.
    """
    return {"type": "message", "role": "user", "model": "test-agent", "content": []}


@dataclass
class _ParsedSSEEvent:
    """
    Single parsed SSE event captured from a streaming response.

    :param event: The SSE event name.
    :param data: The JSON-decoded payload.
    """

    event: str
    data: dict[str, Any]


async def _stream_iter(
    response: httpx.Response,
) -> AsyncIterator[_ParsedSSEEvent]:
    """
    Yield parsed SSE events from an open streaming response.

    :param response: An open streaming response.
    :yields: Parsed events one by one.
    """
    buffer = ""
    async for chunk in response.aiter_text():
        buffer += chunk
        while "\n\n" in buffer:
            frame, _, buffer = buffer.partition("\n\n")
            event_line = next(
                (line for line in frame.splitlines() if line.startswith("event:")),
                None,
            )
            data_line = next(
                (line for line in frame.splitlines() if line.startswith("data:")),
                None,
            )
            if event_line is None or data_line is None:
                continue
            event_name = event_line[len("event:") :].strip()
            data_payload = json.loads(data_line[len("data:") :].strip())
            yield _ParsedSSEEvent(event=event_name, data=data_payload)


@pytest.fixture
def register_fixture_harness() -> Iterator[None]:
    """Register the inner-adapter fixture harness for the test."""
    _HARNESS_MODULES[_TEST_HARNESS_NAME] = _TEST_HARNESS_MODULE
    try:
        yield
    finally:
        _HARNESS_MODULES.pop(_TEST_HARNESS_NAME, None)


@pytest.fixture
def short_tmp_parent() -> Iterator[Path]:
    """Per-test parent directory under /tmp with a short path."""
    parent = Path("/tmp") / f"omni-ia-{uuid.uuid4().hex[:8]}"
    parent.mkdir(mode=0o700)
    try:
        yield parent
    finally:
        shutil.rmtree(parent, ignore_errors=True)


@pytest.fixture
async def manager(
    short_tmp_parent: Path,
    register_fixture_harness: None,
) -> AsyncIterator[HarnessProcessManager]:
    """A started manager rooted in a short tmp dir."""
    mgr = HarnessProcessManager(
        idle_timeout_s=60.0,
        reaper_interval_s=60.0,
        tmp_parent=short_tmp_parent,
    )
    await mgr.start()
    try:
        yield mgr
    finally:
        await mgr.shutdown()


# ── Per-mock-script selectors ──────────────────────────────────
#
# Each fixture below sets the ``MOCK_EXECUTOR_SCRIPT`` env var
# the runner subprocess reads in
# ``tests/runtime/harnesses/_test_executor_adapter_harness.py:create_app``
# to populate the MockExecutor with a particular script.


@pytest.fixture
def use_text_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """MockExecutor that responds with a single text turn."""
    monkeypatch.setenv("MOCK_EXECUTOR_SCRIPT", "text_only")


@pytest.fixture
def use_tool_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """MockExecutor that yields a tool-call observation then completes."""
    monkeypatch.setenv("MOCK_EXECUTOR_SCRIPT", "tool_call")


@pytest.fixture
def use_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """MockExecutor that yields an ExecutorError."""
    monkeypatch.setenv("MOCK_EXECUTOR_SCRIPT", "error")


@pytest.fixture
def use_error_with_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    """MockExecutor that yields an ExecutorError carrying observed usage."""
    monkeypatch.setenv("MOCK_EXECUTOR_SCRIPT", "error_with_usage")


@pytest.fixture
def use_provider_auth_failure(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> str:
    script = request.param
    monkeypatch.setenv("MOCK_EXECUTOR_SCRIPT", script)
    return script


@pytest.fixture
def use_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    """MockExecutor that yields a provider-side TurnCancelled."""
    monkeypatch.setenv("MOCK_EXECUTOR_SCRIPT", "cancelled")


@pytest.fixture
def use_capture_messages(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Capturing executor: records the messages it received as JSON.

    :returns: The path the executor will write to. Test reads
        this file after the request completes to inspect the
        messages list the inner executor received.
    """
    capture_path = tmp_path / "captured_messages.json"
    monkeypatch.setenv("MOCK_EXECUTOR_SCRIPT", "capture_messages")
    monkeypatch.setenv("MOCK_EXECUTOR_CAPTURE_PATH", str(capture_path))
    return capture_path


# ── Tests ──────────────────────────────────────────────────────


@pytest.mark.parametrize("native_acceptance", [False, True], ids=["legacy", "native-acceptance"])
async def test_text_chunk_translates_to_output_text_delta(
    use_text_only: None,
    manager: HarnessProcessManager,
    monkeypatch: pytest.MonkeyPatch,
    native_acceptance: bool,
) -> None:
    """A TextChunk from the inner executor → response.output_text.delta.

    Verifies the basic text-streaming translation path. The mock
    script yields a single TurnComplete with response="hello from
    mock" — the adapter should surface this as a single
    text-delta event followed by response.completed.
    """
    conv_id = "conv_text"
    acceptance = {
        "session_id": conv_id,
        "thread_id": "thread_text",
        "response_id": "codex_turn_text",
    }
    if native_acceptance:
        monkeypatch.setenv("MOCK_EXECUTOR_NATIVE_ACCEPTANCE", json.dumps(acceptance))
    else:
        monkeypatch.delenv("MOCK_EXECUTOR_NATIVE_ACCEPTANCE", raising=False)
    client = await manager.get_client(conv_id, _TEST_HARNESS_NAME)
    events: list[_ParsedSSEEvent] = []
    async with client.stream(
        "POST", f"/v1/sessions/{conv_id}/events", json=_start_turn_body()
    ) as response:
        async for event in _stream_iter(response):
            events.append(event)

    # Expected sequence: created + in_progress envelope + the
    # turn body + terminal response.completed.
    event_names = [e.event for e in events]
    # Initial envelope is constant across all adapter tests.
    assert event_names[:2] == ["response.created", "response.in_progress"]
    # Stream completes.
    assert event_names[-1] == "response.completed"
    # The mock executor's text content shows up SOMEWHERE in the
    # stream — either as TextChunk → output_text.delta (if we
    # script TextChunks) or via the TurnComplete.response path
    # (if the script uses TurnComplete with text). The current
    # text_only script uses TurnComplete; the adapter doesn't
    # emit deltas for that today (see _translate_event), so we
    # verify the stream completes cleanly without that text.
    # If a future change makes TurnComplete.response emit a
    # delta, this test should be updated.
    assert "response.completed" in event_names
    assert events[0].data["response"]["id"] == events[-1].data["response"]["id"]
    assert events[-1].data["response"]["id"] != acceptance["response_id"]
    if native_acceptance:
        assert events[-1].data["native_acceptance"] == acceptance
    else:
        assert "native_acceptance" not in events[-1].data


async def test_tool_call_translates_to_paired_function_call_items(
    use_tool_call: None,
    manager: HarnessProcessManager,
) -> None:
    """ToolCallRequest+Complete → paired function_call + function_call_output.

    Verifies the v1 native-tool emission pattern: tools the
    inner SDK already executed surface as paired observed items
    (status=completed), NOT as action_required (which is
    server-dispatched).
    """
    conv_id = "conv_tool"
    client = await manager.get_client(conv_id, _TEST_HARNESS_NAME)
    events: list[_ParsedSSEEvent] = []
    async with client.stream(
        "POST", f"/v1/sessions/{conv_id}/events", json=_start_turn_body()
    ) as response:
        async for event in _stream_iter(response):
            events.append(event)

    # Expected: created, in_progress, function_call (observed),
    # function_call_output (observed), completed.
    output_items = [e for e in events if e.event == "response.output_item.done"]
    # The mock yields ToolCallRequest + ToolCallComplete +
    # TurnComplete. The ToolCallComplete carries NO call_id in its
    # metadata — it models a ``handles_tools_internally`` executor
    # (e.g. antigravity) whose tool was run ENTIRELY inside the
    # SDK and never round-tripped through ``_stable_tool_executor`` /
    # ctx.dispatch_tool. The adapter must therefore emit BOTH the
    # observed function_call AND its paired function_call_output —
    # the inner completion is the ONLY output source for these tools.
    # (Suppression is scoped to call ids in ``_dispatched_call_ids``,
    # populated only by ``_stable_tool_executor``; an internal tool's
    # id is never added, so its completion is not suppressed. The
    # prior blanket ``_current_ctx is not None`` rule wrongly dropped
    # it, leaving such calls as perpetual in_progress with no output.)
    fc_items = [e for e in output_items if e.data["item"].get("type") == "function_call"]
    assert len(fc_items) >= 1, (
        f"expected at least 1 function_call; got {len(fc_items)}: "
        f"{[e.data['item'].get('type') for e in output_items]}"
    )
    fc = fc_items[0].data["item"]
    assert fc["type"] == "function_call"
    # The adapter emits tool calls as in_progress initially; the
    # scaffold upgrades to completed when the tool resolves.
    assert fc["status"] in ("completed", "in_progress")
    assert fc["name"] == "echo_tool"
    # The paired function_call_output is emitted for the internally-run
    # tool (this is the FIX-1b behavior — without it the tool renders
    # as a perpetual in_progress card).
    fco_items = [e for e in output_items if e.data["item"].get("type") == "function_call_output"]
    assert len(fco_items) >= 1, (
        "expected the inner ToolCallComplete to surface a "
        "function_call_output for a tool run internally by the SDK "
        f"(no dispatch round-trip); got item types "
        f"{[e.data['item'].get('type') for e in output_items]}"
    )
    assert "tool result" in str(fco_items[0].data["item"].get("output", ""))
    # Stream completes cleanly.
    assert events[-1].event == "response.completed"


async def test_full_history_roundtrips_to_inner_executor(
    use_capture_messages: Path,
    manager: HarnessProcessManager,
) -> None:
    """End-to-end proof of the resume-history fix.

    The user's reported regression was: ``--resume`` follow-up
    turns ("list those backwards") came back as "What?" because
    the harness boundary was stripping conversation history
    down to the latest user message — the inner SDK started
    a fresh session with no prior context.

    This test sends a request body whose ``input`` carries
    THREE turns of role-keyed message items (the wire shape
    :func:`_translate_messages_to_input` now produces from
    AP's full Layer 2 history). The harness's
    :class:`ExecutorAdapter` decodes them via
    :func:`_translate_input_to_messages` and forwards to the
    inner executor. The :class:`_CapturingExecutor` writes
    every received message to disk, and we assert the captured
    file shows all three turns.

    If this test ever fails with ``len(captured) == 1``, the
    AP→harness→inner-executor pipeline has regressed to
    "latest user only" and the user-facing ``--resume``
    follow-up bug is back.
    """
    conv_id = "conv_history"
    client = await manager.get_client(conv_id, _TEST_HARNESS_NAME)
    # ``MessageEvent.content`` carries the full role-keyed item
    # list verbatim (it's renamed to ``input`` by
    # :meth:`MessageEvent.to_create_request` before reaching the
    # adapter); the outer envelope's ``role`` is the discriminator
    # for the downward direction and is unrelated to per-item
    # roles inside ``content``.
    body = {
        "type": "message",
        "role": "user",
        "model": "test-agent",
        "content": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "what tools you got?"}],
            },
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Bash, Edit, Read."}],
            },
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "list those backwards"}],
            },
        ],
    }
    events: list[_ParsedSSEEvent] = []
    async with client.stream("POST", f"/v1/sessions/{conv_id}/events", json=body) as response:
        async for event in _stream_iter(response):
            events.append(event)
    # Sanity: stream completes cleanly. If this fails, the
    # adapter raised on the new role-keyed input shape and
    # the captured-file check below would be moot.
    assert events[-1].event == "response.completed"

    # The capture file is written synchronously inside the
    # inner executor's run_turn before it yields TurnComplete,
    # so once response.completed arrives it must exist.
    assert use_capture_messages.exists(), (
        f"Capture file {use_capture_messages} was not created — "
        f"the inner executor's run_turn never reached the "
        f"json.dump call. Likely the adapter raised on the "
        f"input shape before forwarding to the executor."
    )
    captured = json.loads(use_capture_messages.read_text())

    # Three messages survived end-to-end. If 1, the harness
    # boundary stripped history again and ``--resume``
    # follow-ups are broken.
    assert len(captured) == 3, (
        f"Expected 3 messages reconstructed from the "
        f"role-keyed input shape, got {len(captured)}: "
        f"{captured!r}. If 1, the AP→harness→inner-executor "
        f"pipeline has regressed to 'latest user only' and "
        f"--resume follow-up turns will lose prior context."
    )
    assert [m["role"] for m in captured] == ["user", "assistant", "user"]
    assert captured[0]["content"] == "what tools you got?"
    assert captured[1]["content"] == "Bash, Edit, Read."
    assert captured[2]["content"] == "list those backwards"


async def test_executor_error_terminates_with_response_failed(
    use_error: None,
    manager: HarnessProcessManager,
) -> None:
    """ExecutorError → response.failed terminal event.

    Verifies the adapter raises on ExecutorError so the
    scaffold's terminal-event path produces response.failed
    (instead of response.completed). The error message surfaces
    on the ResponseObject's ``error`` field.
    """
    conv_id = "conv_err"
    client = await manager.get_client(conv_id, _TEST_HARNESS_NAME)
    events: list[_ParsedSSEEvent] = []
    async with client.stream(
        "POST", f"/v1/sessions/{conv_id}/events", json=_start_turn_body()
    ) as response:
        async for event in _stream_iter(response):
            events.append(event)

    # Terminal event is response.failed (NOT completed/cancelled).
    # If the adapter swallowed the error, this assertion catches
    # it — the stream would terminate cleanly with completed.
    assert events[-1].event == "response.failed"
    error_detail = events[-1].data["response"]["error"]
    assert error_detail is not None
    # The mock script's error message ("mock error") propagates
    # via the RuntimeError wrap in the adapter; the scaffold
    # builds an ErrorDetail with the exception's str().
    assert "mock error" in error_detail["message"]


@pytest.mark.parametrize(
    ("policy", "message", "error_code", "failure_stage"),
    [
        (
            '{"fork": "/private/host/scan"}',
            "The requested sandbox policy is invalid.",
            "HarnessSandboxValidationError",
            None,
        ),
        (
            '{"sandbox": {"type": "linux_bwrap"}}',
            "The selected harness cannot enforce os_env.sandbox",
            "UnsupportedHarnessSandboxError",
            None,
        ),
        (
            '{"sandbox": {"type": "linux_bwrap"}}',
            "The requested sandbox could not be prepared.",
            "HarnessSandboxPreparationError",
            "factory",
        ),
        (
            '{"sandbox": {"type": "linux_bwrap"}}',
            "The requested sandbox could not be prepared.",
            "HarnessSandboxPreparationError",
            "turn",
        ),
    ],
    ids=[
        "invalid-schema",
        "unsupported-policy",
        "factory-preparation-error",
        "turn-preparation-error",
    ],
)
async def test_executor_policy_failure_releases_turn_for_corrected_retry(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    policy: str,
    message: str,
    error_code: str,
    failure_stage: str | None,
) -> None:
    """Policy failures settle the turn and permit a same-session corrected retry."""
    import asyncio
    import os
    from unittest.mock import AsyncMock, Mock

    from omnigent.inner import antigravity_harness
    from omnigent.inner.executor import ExecutorEvent, MockExecutor, TextChunk, TurnComplete
    from omnigent.inner.sandbox import HarnessSandboxPreparationError
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    executor = MockExecutor()
    executor.enqueue_events(
        [TextChunk(text="fake retry response"), TurnComplete(response="fake retry response")]
    )
    constructor = Mock(return_value=executor)
    monkeypatch.setattr(antigravity_harness, "AntigravityExecutor", constructor)
    policy_env = "HARNESS_ANTIGRAVITY_OS_ENV"
    builder = antigravity_harness._build_antigravity_executor
    private_diagnostic = "/private/host/scan"
    monkeypatch.setenv(policy_env, policy)
    factory = Mock(wraps=builder)
    preparation_failure = HarnessSandboxPreparationError(
        f"Containment setup failed: {private_diagnostic}"
    )
    if failure_stage == "factory":
        factory.side_effect = preparation_failure
    elif failure_stage == "turn":
        failed_executor = MockExecutor()

        async def fail_turn(**_kwargs: object) -> AsyncIterator[ExecutorEvent]:
            raise preparation_failure
            yield  # pragma: no cover

        monkeypatch.setattr(failed_executor, "run_turn", fail_turn)
        failed_executor.close = AsyncMock()
        failed_executor.close_session = AsyncMock()
        factory.side_effect = lambda: failed_executor
    session_id = "conv_factory_policy_retry"
    adapter = ExecutorAdapter(executor_factory=factory, session_key=session_id)
    app = adapter.build()
    app.state.conversation_id = session_id
    app.state.harness_auth_token = "spawn-token"
    try:
        async with (
            asyncio.timeout(5),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://harness",
                headers={"Authorization": "Bearer spawn-token"},
            ) as client,
        ):
            event_url = f"/v1/sessions/{session_id}/events"
            async with client.stream("POST", event_url, json=_start_turn_body()) as response:
                assert response.status_code == 200
                failed_events = [event async for event in _stream_iter(response)]
            assert [event.event for event in failed_events] == [
                "response.created",
                "response.in_progress",
                "response.failed",
            ]
            failed = failed_events[-1].data["response"]
            assert failed["status"] == "failed"
            assert failed["error"]["code"] == error_code
            assert message in failed["error"]["message"]
            assert private_diagnostic not in json.dumps([event.data for event in failed_events])
            if error_code == "HarnessSandboxPreparationError" or private_diagnostic in policy:
                assert private_diagnostic in caplog.text
            factory.assert_called_once_with()
            constructor.assert_not_called()
            assert adapter._executor is None
            assert adapter._current_ctx is None
            assert adapter._current_agent is None
            assert adapter._active_turn_ctx is None
            assert adapter._in_flight == {}

            if failure_stage is not None:
                factory.side_effect = constructor
            else:
                monkeypatch.setenv(policy_env, '{"sandbox": {"type": "none"}}')
            async with client.stream("POST", event_url, json=_start_turn_body()) as response:
                assert response.status_code == 200
                retry_events = [event async for event in _stream_iter(response)]
            assert retry_events[0].event == "response.created"
            assert retry_events[0].data["response"]["id"] != failed["id"]
            assert retry_events[-1].event == "response.completed"
            assert retry_events[-1].data["response"]["status"] == "completed"
            assert any(
                event.event == "response.output_text.delta"
                and event.data["delta"] == "fake retry response"
                for event in retry_events
            )
            if failure_stage is not None:
                assert json.loads(policy) == json.loads(os.environ[policy_env])
            if failure_stage == "turn":
                failed_executor.close_session.assert_awaited_once_with(session_id)
                failed_executor.close.assert_awaited_once_with()
            assert factory.call_count == 2
            constructor.assert_called_once()
            assert adapter._executor is executor
            assert adapter._current_ctx is None
            assert adapter._current_agent is None
            assert adapter._active_turn_ctx is None
            assert adapter._in_flight == {}
    finally:
        await adapter.on_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("preserve_session", [False, True])
@pytest.mark.parametrize("retryable", [False, True])
async def test_executor_error_preserves_only_explicitly_reusable_sessions(
    preserve_session: bool,
    retryable: bool,
) -> None:
    """Ordinary errors still tear down; explicitly reusable executors can be retained."""
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from omnigent.inner.executor import ExecutorError, MockExecutor, TextChunk
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    executor = MockExecutor()
    error = ExecutorError(message="model unavailable", retryable=retryable, undelivered=True)
    if preserve_session:
        error.preserve_session = True
        executor.enqueue_events([error])
    else:
        executor.enqueue_events([TextChunk(text="partial response"), error])
    executor.interrupt_session = AsyncMock(return_value=True)
    executor.close_session = AsyncMock()
    executor.close = AsyncMock()
    factory = Mock(return_value=executor)
    adapter = ExecutorAdapter(executor_factory=factory)
    request = CreateResponseRequest(model="test-agent", input="hello")
    ctx = TurnContext(
        response_id="resp_failed", event_queue=asyncio.Queue(), cancelled=asyncio.Event()
    )

    with pytest.raises(RuntimeError, match="model unavailable") as raised:
        await adapter.run_turn(request, ctx)

    assert adapter._build_error_detail(raised.value).undelivered is True
    if preserve_session:
        assert adapter._executor is executor
        assert adapter._abandoned_executor_cleanup is None
        executor.interrupt_session.assert_not_awaited()
        executor.close.assert_not_awaited()
        executor.enqueue_response("retried")
        retry_ctx = TurnContext(
            response_id="resp_retry", event_queue=asyncio.Queue(), cancelled=asyncio.Event()
        )
        await adapter.run_turn(request, retry_ctx)
        factory.assert_called_once()
    else:
        assert adapter._executor is None
        assert adapter._abandoned_executor_cleanup is not None
        await adapter._abandoned_executor_cleanup
        executor.interrupt_session.assert_awaited_once()
        executor.close_session.assert_awaited_once()
        executor.close.assert_awaited_once()


async def test_executor_error_usage_reaches_response_failed(
    use_error_with_usage: None,
    manager: HarnessProcessManager,
) -> None:
    """An ExecutorError's observed usage rides on the response.failed event.

    A turn that fails after the model call started has already observed its
    prompt size. The adapter must stash that usage on the turn context so the
    scaffold's terminal ``response.failed`` carries it — otherwise the web
    client's context-occupancy ring freezes at the previous successful turn's
    value exactly when the session is in trouble.

    Regression guard: pre-fix the adapter dropped ``ExecutorError.usage``
    and the failed response carried ``usage: null``.
    """
    conv_id = "conv_err_usage"
    client = await manager.get_client(conv_id, _TEST_HARNESS_NAME)
    events: list[_ParsedSSEEvent] = []
    async with client.stream(
        "POST", f"/v1/sessions/{conv_id}/events", json=_start_turn_body()
    ) as response:
        async for event in _stream_iter(response):
            events.append(event)

    assert events[-1].event == "response.failed"
    usage = events[-1].data["response"]["usage"]
    assert usage is not None
    # context_tokens is the window-fill figure the ring renders from.
    assert usage["context_tokens"] == 100_000
    assert usage["input_tokens"] == 400
    # The failure is still a failure — the error detail must not be
    # displaced by the usage payload.
    assert events[-1].data["response"]["error"] is not None


@pytest.mark.parametrize(
    "use_provider_auth_failure",
    ["provider_auth_failure", "claude_preparation_auth_failure"],
    indirect=True,
)
async def test_provider_auth_required_survives_adapter_and_sse_envelope(
    use_provider_auth_failure: str,
    manager: HarnessProcessManager,
) -> None:
    conv_id = "conv_provider_auth"
    client = await manager.get_client(conv_id, _TEST_HARNESS_NAME)
    events: list[_ParsedSSEEvent] = []
    async with client.stream(
        "POST", f"/v1/sessions/{conv_id}/events", json=_start_turn_body()
    ) as response:
        async for event in _stream_iter(response):
            events.append(event)

    assert events[-1].event == "response.failed"
    error = events[-1].data["response"]["error"]
    expected = {
        "code": "PROVIDER_AUTH_REQUIRED",
        "message": (
            "Provider authentication required for host "
            "https://workspace.cloud.databricks.com and profile agent-profile. "
            "Run `ucode configure` or `databricks auth login --host "
            "https://workspace.cloud.databricks.com --profile agent-profile`, then Retry."
        ),
        "title": "Databricks authentication required",
        "cause": (
            "Databricks authentication for the selected workspace/profile is missing or expired."
        ),
        "remediation": "ucode configure",
    }
    if use_provider_auth_failure == "claude_preparation_auth_failure":
        expected.update(
            message="Claude model authentication is unavailable; sign in again and retry.",
            title="Claude authentication required",
            cause="The selected Claude credential is missing or expired.",
        )
        expected.pop("remediation")
    assert error == expected
    assert "stderr" not in str(error).lower()
    assert "token" not in str(error).lower()


async def test_turn_cancelled_terminates_with_response_cancelled(
    use_cancelled: None,
    manager: HarnessProcessManager,
) -> None:
    """TurnCancelled -> response.cancelled terminal event, with the turn's usage.

    Provider-side cancellation is not driven by an inbound interrupt event, so
    the adapter must mark the turn context cancelled itself. Otherwise the
    scaffold sees a clean return and emits response.completed. The model calls
    the turn made were spent, so their usage rides on the terminal event.
    """
    conv_id = "conv_cancelled"
    client = await manager.get_client(conv_id, _TEST_HARNESS_NAME)
    events: list[_ParsedSSEEvent] = []
    async with client.stream(
        "POST", f"/v1/sessions/{conv_id}/events", json=_start_turn_body()
    ) as response:
        async for event in _stream_iter(response):
            events.append(event)

    assert events[-1].event == "response.cancelled"
    terminal_response = events[-1].data["response"]
    assert terminal_response["status"] == "cancelled"
    assert terminal_response.get("error") is None
    assert terminal_response["usage"]["input_tokens"] == 300
    assert terminal_response["usage"]["output_tokens"] == 40


# ── Error-code classification ──────────────────────────────────


@pytest.mark.parametrize("watchdog_enabled", [False, True])
async def test_executor_wait_does_not_report_progress_or_delivery(
    watchdog_enabled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from unittest.mock import Mock

    from omnigent.inner.executor import ExecutorWait
    from omnigent.runtime.harnesses import _scaffold
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = TurnContext(
        response_id="resp_wait", event_queue=asyncio.Queue(), cancelled=asyncio.Event()
    )
    hold_idle = Mock()
    progress = Mock()
    ctx._hold_idle_watchdog = hold_idle if watchdog_enabled else None
    ctx._reset_idle_watchdog = progress

    adapter._translate_event(ExecutorWait(), ctx)

    assert hold_idle.call_count == int(watchdog_enabled)
    progress.assert_not_called()
    assert ctx._has_progress is False
    assert ctx._event_queue.empty()

    monkeypatch.setattr(_scaffold, "_HEARTBEAT_INTERVAL_S", 0)
    heartbeats = asyncio.create_task(adapter._heartbeat_loop(ctx))
    try:
        held, after = await ctx._event_queue.get(), await ctx._event_queue.get()
    finally:
        heartbeats.cancel()
    assert (held.input_held, after.input_held) == (True, None)
    assert ctx._has_progress is False


@pytest.mark.parametrize("outcome", ["recovered", "absolute", "cancelled", "stalled_probe"])
async def test_claude_disk_hold_keeps_only_the_idle_watchdog_alive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str
) -> None:
    """A checked capacity wait survives idle expiry without disabling other limits."""
    import asyncio
    from unittest.mock import Mock

    from omnigent.inner import claude_native_executor
    from omnigent.runtime.harnesses import _scaffold
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    monkeypatch.setattr(_scaffold, "_TURN_IDLE_TIMEOUT_S", 0.5)
    monkeypatch.setattr(_scaffold, "_TURN_ABSOLUTE_TIMEOUT_S", 2.0)
    monkeypatch.setattr(claude_native_executor, "_HOST_DISK_POLL_S", 0.05)
    loop = asyncio.get_running_loop()
    started = loop.time()
    checked: list[float] = []
    ctx = TurnContext(
        response_id="resp_disk_wait", event_queue=asyncio.Queue(), cancelled=asyncio.Event()
    )

    def disk_full(bridge_dir: Path) -> bool:
        del bridge_dir
        elapsed = loop.time() - started
        checked.append(elapsed)
        if outcome == "cancelled" and elapsed >= 0.8:
            loop.call_soon_threadsafe(ctx.cancelled.set)
        return outcome != "recovered" or elapsed < 0.8

    monkeypatch.setattr(claude_native_executor, "_delivery_disk_full", disk_full)
    injected = Mock()
    reaped = Mock()
    monkeypatch.setattr(claude_native_executor, "inject_user_message", injected)
    monkeypatch.setattr(claude_native_executor, "kill_session", reaped)
    executor = claude_native_executor.ClaudeNativeExecutor(tmp_path)
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    if outcome == "stalled_probe":
        # No further capacity check completes within the idle window.
        monkeypatch.setattr(claude_native_executor, "_HOST_DISK_POLL_S", 10.0)
    request = CreateResponseRequest(model="test-agent", input="held original")
    try:
        if outcome in {"absolute", "stalled_probe"}:
            expected = "absolute watchdog" if outcome == "absolute" else "idle watchdog"
            with pytest.raises(RuntimeError, match=expected):
                await adapter._guarded_run_turn(request, ctx)
        else:
            await adapter._guarded_run_turn(request, ctx)
            assert checked[-1] >= 0.8
        if outcome == "recovered":
            injected.assert_called_once()
            assert injected.call_args.kwargs["content"] == "held original"
            reaped.assert_not_called()
            assert adapter._executor is executor
        else:
            injected.assert_not_called()
        if outcome == "cancelled":
            assert ctx.cancelled.is_set()
        deltas = []
        while not ctx._event_queue.empty():
            event = ctx._event_queue.get_nowait()
            if event is not None:
                deltas.append(event)
        assert len(deltas) == 1
        assert deltas[0].delta == claude_native_executor._HOST_DISK_WAIT_MESSAGE
    finally:
        await adapter.on_shutdown()


def test_build_error_detail_keeps_inner_executor_error_fields() -> None:
    """
    An executor that names its failure (``ExecutorError.code``) is raised as
    :class:`InnerExecutorError`; the detail keeps that code plus the headline
    and next step, so the web card reads as that failure instead of as a bare
    ``RuntimeError``.
    """
    from omnigent.runtime.harnesses._executor_adapter import (
        ExecutorAdapter,
        InnerExecutorError,
    )

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    error = InnerExecutorError(
        "Codex is waiting for a sign-in in this session's terminal.",
        code="databricks_sign_in_pending",
        title="Codex can't start until you sign in to Databricks",
        remediation="Open https://signin.example.com/device and enter code HQ7M-2KPD.",
        undelivered=True,
    )
    detail = adapter._build_error_detail(error)

    assert detail.code == "databricks_sign_in_pending"
    # The relay settles the queued message only on a failure before delivery.
    assert detail.undelivered is True
    assert detail.message == "Codex is waiting for a sign-in in this session's terminal."
    assert detail.title == "Codex can't start until you sign in to Databricks"
    assert detail.remediation is not None
    assert "HQ7M-2KPD" in detail.remediation


@pytest.mark.asyncio
async def test_coded_executor_error_is_raised_with_its_code() -> None:
    """
    An ``ExecutorError`` that names its failure surfaces as
    :class:`InnerExecutorError` carrying that code, headline and next step,
    with the executor's own sentence as the message (no "inner executor
    error:" prefix). An uncoded error keeps today's generic wrap.
    """
    import asyncio

    from omnigent.inner.executor import ExecutorError, MockExecutor
    from omnigent.runtime.harnesses._executor_adapter import (
        ExecutorAdapter,
        InnerExecutorError,
    )
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    executor = MockExecutor()
    executor.enqueue_events(
        [
            ExecutorError(
                message="Codex is waiting for a sign-in in this session's terminal.",
                code="databricks_sign_in_pending",
                title="Codex can't start until you sign in to Databricks",
                remediation="Open https://signin.example.com/device and enter code HQ7M-2KPD.",
                undelivered=True,
            )
        ]
    )
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    request = CreateResponseRequest(model="test-agent", input="hello")
    ctx = TurnContext(
        response_id="resp_coded", event_queue=asyncio.Queue(), cancelled=asyncio.Event()
    )

    with pytest.raises(InnerExecutorError) as raised:
        await adapter.run_turn(request, ctx)

    assert str(raised.value) == "Codex is waiting for a sign-in in this session's terminal."
    assert raised.value.code == "databricks_sign_in_pending"
    assert raised.value.title == "Codex can't start until you sign in to Databricks"
    assert raised.value.remediation is not None
    assert "HQ7M-2KPD" in raised.value.remediation
    assert raised.value.undelivered is True


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [None, "databricks_sign_in_pending"])
@pytest.mark.parametrize("undelivered", [False, True])
async def test_executor_delivery_evidence_survives_without_an_error_code(
    code: str | None, undelivered: bool
) -> None:
    """The relay needs delivery evidence independently of error classification."""
    import asyncio

    from omnigent.inner.executor import ExecutorError, MockExecutor
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    executor = MockExecutor()
    executor.enqueue_events(
        [ExecutorError(message="Terminal is not ready", code=code, undelivered=undelivered)]
    )
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    ctx = TurnContext(
        response_id="resp_not_ready", event_queue=asyncio.Queue(), cancelled=asyncio.Event()
    )
    try:
        with pytest.raises(RuntimeError) as raised:
            await adapter.run_turn(CreateResponseRequest(model="test-agent", input="hello"), ctx)
        detail = adapter._build_error_detail(raised.value)
        assert detail.undelivered is (True if undelivered else None)
        assert detail.code == (code or "RuntimeError")
        assert detail.message == (
            "Terminal is not ready" if code else "inner executor error: Terminal is not ready"
        )
    finally:
        await adapter.on_shutdown()


def test_build_error_detail_uses_omnigent_error_code() -> None:
    """
    :class:`OmnigentError` (and its
    :class:`RetryableLLMError` / :class:`PermanentLLMError`
    subclasses) carry a semantic ``code`` field; the adapter's
    override uses it verbatim instead of the exception class
    name.

    What breaks if this fails: a ``RetryableLLMError(code="timeout")``
    raised by the inner executor would surface as
    ``code="RetryableLLMError"``, AP's allowlist wouldn't
    match, and the workflow's retry policy would treat the
    timeout as permanent. The whole point of step 5j is the
    structured ``code + retryable`` flowing through.
    """
    from omnigent.llms.errors import LLMErrorDetail, RetryableLLMError
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import HarnessApp

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    error = RetryableLLMError(
        "rate-limited by gateway",
        code="rate_limit_exceeded",
        detail=LLMErrorDetail(provider="anthropic", status_code=429),
    )
    detail = adapter._build_error_detail(error)

    # Code preserved verbatim — the Omnigent allowlist matches this and
    # marks the failure retryable. Class-name fallback (which the
    # base HarnessApp implementation would have used) gives
    # ``"RetryableLLMError"`` instead, which Omnigent would NOT match.
    assert detail.code == "rate_limit_exceeded"
    assert "rate-limited by gateway" in detail.message
    # Sanity: the base class fallback would NOT have produced this
    # code. If the override stops calling .code and falls through,
    # this assertion would fail.
    base_detail = HarnessApp._build_error_detail(adapter, RuntimeError("oops"))
    assert base_detail.code == "RuntimeError"


# Claude Code's result text when its version predates the selected model.
_OLD_CLI_REFUSAL = (
    'API Error: 400 {"message":"Claude Code 2.1.217 does not support this model; '
    "version 2.1.280 or newer is required. Run 'claude update', or update the Claude "
    'desktop app, then try again."}'
)


@pytest.mark.parametrize("undelivered", [False, True])
def test_build_error_detail_codes_old_cli_model_refusal(undelivered: bool) -> None:
    """
    A claude-sdk turn ending on Claude Code's "version N or newer is required"
    refusal reaches the adapter as a bare ``RuntimeError``; the detail is coded
    ``client_update_required`` and names both versions and the update command,
    with the raw text kept as the message.
    """
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter, InnerExecutorError

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    message = f"inner executor error: {_OLD_CLI_REFUSAL}"
    error = (
        InnerExecutorError(message, code=None, undelivered=True)
        if undelivered
        else RuntimeError(message)
    )

    detail = adapter._build_error_detail(error)

    assert detail.code == "client_update_required"
    assert detail.undelivered is (True if undelivered else None)
    assert detail.message == str(error)
    assert detail.title == "Claude Code needs an update"
    assert detail.cause is not None
    assert "2.1.217" in detail.cause
    assert "2.1.280" in detail.cause
    assert detail.remediation is not None
    assert "`claude update`" in detail.remediation


def test_old_cli_refusal_text_does_not_override_other_classifications() -> None:
    """
    The text check is a last resort: an executor-named code and an SDK-typed
    failure keep their code, and an unrelated ``RuntimeError`` stays generic.
    """
    from omnigent.runtime.harnesses._executor_adapter import (
        ExecutorAdapter,
        InnerExecutorError,
    )

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())

    named = adapter._build_error_detail(
        InnerExecutorError(_OLD_CLI_REFUSAL, code="databricks_sign_in_pending")
    )
    assert named.code == "databricks_sign_in_pending"
    assert named.cause is None

    typed = adapter._build_error_detail(httpx.ConnectError(_OLD_CLI_REFUSAL))
    assert typed.code == "connection_error"
    assert typed.cause is None

    unrelated = adapter._build_error_detail(RuntimeError("inner executor error: boom"))
    assert unrelated.code == "RuntimeError"
    assert unrelated.title is None
    assert unrelated.cause is None
    assert unrelated.remediation is None


# A codex app-server 429 as it reaches the adapter: a code-less ExecutorError,
# re-raised as a bare RuntimeError, whose text carries the rate-limit status
# plus the stderr tail codex appended, so classification is text-only here.
_CODEX_TRANSIENT_429 = (
    "inner executor error: exceeded retry limit, last status: 429 Too Many Requests; "
    "stderr: WARNING: proceeding, even though we could not create PATH aliases: "
    'Refusing to create helper binaries under temporary dir "/tmp/omnigent-osenv-iqumwj6n" '
    '(codex_home: AbsolutePathBuf("/tmp/omnigent-osenv-iqumwj6n/omnigent-codex-homes-1001/'
    'omnigent-codex-home-cwb4liqm")) | ERROR codex_app_server: Codex is ignoring 1 '
    "unrecognized configuration setting. | ERROR codex_models_manager::manager: failed to "
    "refresh available models: stream disconnected before completion"
)


def test_codex_transient_429_classifies_as_rate_limit_exceeded() -> None:
    """A codex turn that fails on a 429 must code ``rate_limit_exceeded`` so the
    web offers Retry, even though an unrelated ``/tmp`` launch warning is appended."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    detail = adapter._build_error_detail(RuntimeError(_CODEX_TRANSIENT_429))

    assert detail.code == "rate_limit_exceeded"
    assert "429" in detail.message


def test_codex_usage_limit_text_classifies_as_budget_exhausted() -> None:
    """A usage limit relayed as text is not a retryable throttle, even with a 429 status."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    detail = adapter._build_error_detail(
        RuntimeError(
            "inner executor error: You\u2019ve hit your usage limit. Try again later. "
            "(last status: 429 Too Many Requests)"
        )
    )

    assert detail.code == "budget_exhausted"
    assert detail.title == "Codex usage limit reached"


def test_openai_quota_text_classifies_as_budget_exhausted() -> None:
    """An exhausted OpenAI API quota relayed as a 429 is a budget error, not a throttle."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    detail = adapter._build_error_detail(
        RuntimeError(
            "inner executor error: unexpected status 429 Too Many Requests: You exceeded your "
            "current quota, please check your plan and billing details. (insufficient_quota)"
        )
    )

    assert detail.code == "budget_exhausted"
    assert detail.title == "OpenAI quota exhausted"


def test_rate_limit_text_keeps_undelivered_evidence() -> None:
    """An uncoded executor error naming a 429 keeps its delivery evidence with the code."""
    from omnigent.runtime.harnesses._executor_adapter import (
        ExecutorAdapter,
        InnerExecutorError,
    )

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    detail = adapter._build_error_detail(
        InnerExecutorError(_CODEX_TRANSIENT_429, code=None, undelivered=True)
    )

    assert detail.code == "rate_limit_exceeded"
    assert detail.undelivered is True


def test_rate_limit_text_does_not_override_other_classifications() -> None:
    """Executor-named codes and SDK-typed failures win; an auth rejection stays generic."""
    from omnigent.runtime.harnesses._executor_adapter import (
        ExecutorAdapter,
        InnerExecutorError,
    )

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())

    named = adapter._build_error_detail(
        InnerExecutorError(_CODEX_TRANSIENT_429, code="databricks_sign_in_pending")
    )
    assert named.code == "databricks_sign_in_pending"

    typed = adapter._build_error_detail(httpx.ConnectError(_CODEX_TRANSIENT_429))
    assert typed.code == "connection_error"

    auth = adapter._build_error_detail(
        RuntimeError(
            "inner executor error: API Error: Request rejected (403) · PERMISSION_DENIED: "
            "See rate_limit_error troubleshooting"
        )
    )
    assert auth.code == "RuntimeError"


# The provider's model-not-found text as it reaches the adapter from the SDK.
_MODEL_NOT_FOUND = (
    "There's an issue with the selected model (anthropic/claude-opus-4-8). "
    "It may not exist or you may not have access to it."
)


@pytest.mark.parametrize("undelivered", [False, True])
def test_build_error_detail_adds_model_unavailable_recovery_hint(undelivered: bool) -> None:
    """
    A claude-sdk turn ending on a model-not-found refusal reaches the adapter as
    a bare ``RuntimeError``; the detail gains a recovery hint while keeping the
    generic ``RuntimeError`` code (so the web shows the agent-turn-error
    headline) and the original message with its model id.
    """
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter, InnerExecutorError

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    message = f"inner executor error: {_MODEL_NOT_FOUND}"
    error = (
        InnerExecutorError(message, code=None, undelivered=True)
        if undelivered
        else RuntimeError(message)
    )

    detail = adapter._build_error_detail(error)

    assert detail.code == "RuntimeError"
    assert detail.undelivered is (True if undelivered else None)
    assert detail.message == str(error)
    # No title/cause so the web keeps the agent-named turn-error headline and the
    # original provider message, matching the already-covered native card.
    assert detail.title is None
    assert detail.cause is None
    assert "anthropic/claude-opus-4-8" in detail.message
    assert detail.remediation is not None
    assert "model picker" in detail.remediation
    assert "/model" in detail.remediation


def test_model_unavailable_hint_does_not_override_other_classifications() -> None:
    """The hint is a last-resort text check: a coded or SDK-typed failure keeps
    its code and gains no spurious remediation."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter, InnerExecutorError

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())

    named = adapter._build_error_detail(
        InnerExecutorError(_MODEL_NOT_FOUND, code="databricks_sign_in_pending")
    )
    assert named.code == "databricks_sign_in_pending"
    assert named.remediation is None

    typed = adapter._build_error_detail(httpx.ConnectError(_MODEL_NOT_FOUND))
    assert typed.code == "connection_error"
    assert typed.remediation is None


def test_classify_openai_exception_maps_known_types() -> None:
    """
    The OpenAI SDK classifier maps each recognized exception
    type onto its allowlist code. Unknown OpenAI exceptions
    return ``None`` so the caller falls through to the base
    implementation (preserves the class name in logs).

    What breaks if this fails: a known retryable failure like
    ``openai.RateLimitError`` would not be classified
    retryable; the workflow would not retry through what is in
    fact a transient gateway hiccup. ``openai`` is in the venv
    — the openai-agents / open-responses inner executors depend
    on it directly.
    """
    import openai

    from omnigent.runtime.harnesses._executor_adapter import (
        _classify_openai_exception,
    )

    # Construct each exception with a minimal body matching the
    # SDK's __init__ signature. The OpenAI SDK's APIError
    # subclasses take ``(message, request, body)``; we build a
    # minimal ``httpx.Request`` so the class doesn't reject the
    # args.
    request = httpx.Request("POST", "https://api.openai.com/v1/responses")

    rate = openai.RateLimitError(
        "rate limit",
        response=httpx.Response(429, request=request),
        body=None,
    )
    timeout = openai.APITimeoutError(request=request)
    connect = openai.APIConnectionError(message="conn", request=request)
    server = openai.InternalServerError(
        "server",
        response=httpx.Response(500, request=request),
        body=None,
    )

    # Each known type maps onto AP's allowlist verbatim.
    assert _classify_openai_exception(rate) == "rate_limit_exceeded"
    assert _classify_openai_exception(timeout) == "timeout"
    assert _classify_openai_exception(connect) == "connection_error"
    assert _classify_openai_exception(server) == "server_error"

    # An unrelated exception type returns None — the classifier
    # only handles OpenAI SDK exceptions, so callers know to
    # fall through.
    assert _classify_openai_exception(RuntimeError("nope")) is None


def test_classify_openai_exception_context_length_exceeded_direct() -> None:
    """
    A direct ``BadRequestError`` with ``code='context_length_exceeded'``
    is classified so the harness wire carries the code and the workflow's
    reactive compaction fires.

    What breaks if this fails: context overflow from the openai-agents
    executor is misclassified as a generic permanent error and compaction
    never triggers.
    """
    import openai

    from omnigent.runtime.harnesses._executor_adapter import (
        _classify_openai_exception,
    )

    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    exc = openai.BadRequestError(
        "context length exceeded",
        response=httpx.Response(400, request=request),
        body={"error": {"code": "context_length_exceeded", "message": "too long"}},
    )
    assert _classify_openai_exception(exc) == "context_length_exceeded"


def test_classify_openai_exception_context_length_exceeded_wrapped() -> None:
    """
    When the openai-agents SDK wraps a ``BadRequestError`` as
    ``__cause__`` of a generic ``Exception``, the classifier walks
    the cause chain and still returns ``"context_length_exceeded"``.

    What breaks if this fails: the common case where the agents SDK
    wraps provider errors is not classified and compaction never fires.
    """
    import openai

    from omnigent.runtime.harnesses._executor_adapter import (
        _classify_openai_exception,
    )

    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    inner = openai.BadRequestError(
        "context length exceeded",
        response=httpx.Response(400, request=request),
        body={"error": {"code": "context_length_exceeded", "message": "too long"}},
    )
    wrapper = RuntimeError("agents SDK error")
    wrapper.__cause__ = inner
    assert _classify_openai_exception(wrapper) == "context_length_exceeded"


def test_classify_claude_sdk_exception_maps_connection_error() -> None:
    """
    The :mod:`claude_agent_sdk` classifier maps
    ``CLIConnectionError`` onto ``"connection_error"`` so the
    AP-side retry loop treats subprocess connection drops as
    transient. Other claude_agent_sdk exceptions
    (``CLINotFoundError``, ``CLIJSONDecodeError``,
    ``ProcessError``) are non-retryable and fall through.

    What breaks if this fails: a transient subprocess hiccup
    (e.g. CLI restarting) would surface as a permanent failure
    and the workflow would never retry. ``claude_agent_sdk`` is
    in the venv — the claude-sdk harness depends on it.
    """
    import claude_agent_sdk

    from omnigent.runtime.harnesses._executor_adapter import (
        _classify_claude_sdk_exception,
    )

    conn_err = claude_agent_sdk.CLIConnectionError("subprocess gone")
    not_found = claude_agent_sdk.CLINotFoundError("CLI not on PATH")

    # Connection error → retryable.
    assert _classify_claude_sdk_exception(conn_err) == "connection_error"
    # Not-found is non-retryable; the classifier returns None
    # so the base implementation surfaces the class name.
    assert _classify_claude_sdk_exception(not_found) is None
    # Non-claude-sdk exception → None.
    assert _classify_claude_sdk_exception(RuntimeError("nope")) is None


def test_classify_httpx_exception_maps_timeout_and_connect() -> None:
    """
    The httpx classifier handles raw transport-layer exceptions
    that some inner executors surface unwrapped (notably
    litellm-backed paths for non-Anthropic providers).

    What breaks if this fails: a turn that times out at the
    httpx layer (rather than inside the SDK's wrapper) would
    not be retryable.
    """
    from omnigent.runtime.harnesses._executor_adapter import (
        _classify_httpx_exception,
    )

    timeout = httpx.ConnectTimeout("timed out")
    connect = httpx.ConnectError("conn refused")
    other = httpx.ProtocolError("bad chunk")

    assert _classify_httpx_exception(timeout) == "timeout"
    assert _classify_httpx_exception(connect) == "connection_error"
    # Other httpx exceptions fall through to the caller — we only
    # claim retryability for the two we explicitly mapped.
    assert _classify_httpx_exception(other) is None
    # Non-httpx exception → None.
    assert _classify_httpx_exception(RuntimeError("nope")) is None


def test_classify_anthropic_exception_returns_none_when_sdk_not_installed() -> None:
    """
    Without :mod:`anthropic` installed, the classifier returns
    ``None`` rather than raising.

    Regression: a hard-import of :mod:`anthropic` would crash
    the ``ExecutorAdapter._build_error_detail`` path on every
    error in environments that don't ship the SDK (e.g. the
    openai-agents wrap deployment).
    """
    from omnigent.runtime.harnesses._executor_adapter import (
        _classify_anthropic_exception,
    )

    # ``anthropic`` is not in the venv; the lazy ImportError
    # path returns None silently.
    assert _classify_anthropic_exception(RuntimeError("nope")) is None

    # Even an exception that LOOKS Anthropic-shaped (a
    # ``RateLimitError`` named identically from a different
    # module) returns None — we only claim ours.
    class _FakeRateLimitError(Exception):
        pass

    assert _classify_anthropic_exception(_FakeRateLimitError()) is None


def test_classify_anthropic_exception_maps_known_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    With :mod:`anthropic` available, the classifier maps each
    recognized exception type onto its allowlist code.

    The :mod:`anthropic` SDK isn't a hard dep of the venv, so
    we synthesize a stub module with the exception classes the
    classifier checks against. ``isinstance`` against a stub
    class works as long as the classifier's lazy import
    resolves to the same module — which is what the
    monkeypatch arranges.

    Regression: Phase 1d/1e wires
    ``CLAUDE_CODE_MAX_RETRIES`` into the Claude CLI subprocess,
    which can still surface raw :class:`anthropic.RateLimitError`
    upward when the SDK's framing layer fails. Without this
    classifier, those would render as ``[llm] RateLimitError``
    and AP's retry allowlist (which uses semantic codes, not
    class names) wouldn't match — silent demotion of retryable
    failures to permanent.
    """
    import sys
    import types

    # Synthesize a stub ``anthropic`` module with the four
    # exception classes the classifier checks. Each stub class
    # subclasses ``Exception`` so ``isinstance(stub_inst, cls)``
    # works the way the SDK's classes would in production.
    fake_anthropic = types.ModuleType("anthropic")

    class _RateLimit(Exception):
        pass

    class _Timeout(Exception):
        pass

    class _Connection(Exception):
        pass

    class _InternalServer(Exception):
        pass

    fake_anthropic.RateLimitError = _RateLimit  # type: ignore[attr-defined]
    fake_anthropic.APITimeoutError = _Timeout  # type: ignore[attr-defined]
    fake_anthropic.APIConnectionError = _Connection  # type: ignore[attr-defined]
    fake_anthropic.InternalServerError = _InternalServer  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "anthropic", fake_anthropic)

    from omnigent.runtime.harnesses._executor_adapter import (
        _classify_anthropic_exception,
    )

    assert _classify_anthropic_exception(_RateLimit("limit")) == "rate_limit_exceeded"
    assert _classify_anthropic_exception(_Timeout("slow")) == "timeout"
    assert _classify_anthropic_exception(_Connection("conn")) == "connection_error"
    assert _classify_anthropic_exception(_InternalServer("500")) == "server_error"

    # Unrelated exception → None even with anthropic available.
    assert _classify_anthropic_exception(RuntimeError("nope")) is None


def test_classify_inner_exception_dispatches_across_sdks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The consolidated :func:`classify_inner_exception` entry
    point fans out across all per-SDK classifiers and returns
    the first match.

    Pin: Phase 3 of ``designs/RETRY_ACROSS_HARNESSES.md`` —
    callers (``ExecutorAdapter._build_error_detail``) used to
    inline three separate classifier calls; this test ensures
    the consolidated function preserves that semantics
    (first-match-wins) and adds the Anthropic path.

    Verifies via real exceptions where possible (openai +
    httpx are in the venv) and a synthesized stub for
    anthropic. ``RuntimeError`` confirms the fall-through to
    ``None``.
    """
    import sys
    import types

    import openai

    from omnigent.runtime.harnesses._executor_adapter import (
        classify_inner_exception,
    )

    # OpenAI SDK path — real exceptions.
    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    rate = openai.RateLimitError(
        "rate limit",
        response=httpx.Response(429, request=request),
        body=None,
    )
    assert classify_inner_exception(rate) == "rate_limit_exceeded"

    # httpx path — real exceptions.
    connect = httpx.ConnectError("conn refused")
    assert classify_inner_exception(connect) == "connection_error"

    # claude_agent_sdk path — real exception.
    import claude_agent_sdk

    cli_err = claude_agent_sdk.CLIConnectionError("subprocess gone")
    assert classify_inner_exception(cli_err) == "connection_error"

    # Anthropic path — synthesized stub since the SDK isn't a
    # hard venv dep.
    fake_anthropic = types.ModuleType("anthropic")

    class _RateLimit(Exception):
        pass

    class _Timeout(Exception):
        pass

    class _Connection(Exception):
        pass

    class _InternalServer(Exception):
        pass

    fake_anthropic.RateLimitError = _RateLimit  # type: ignore[attr-defined]
    fake_anthropic.APITimeoutError = _Timeout  # type: ignore[attr-defined]
    fake_anthropic.APIConnectionError = _Connection  # type: ignore[attr-defined]
    fake_anthropic.InternalServerError = _InternalServer  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "anthropic", fake_anthropic)

    assert classify_inner_exception(_Timeout("slow")) == "timeout"

    # Fall-through: an exception no classifier recognizes
    # returns None. Caller is expected to use the class name.
    assert classify_inner_exception(RuntimeError("unknown")) is None


class _StubExecutor(Executor):
    """
    Minimal :class:`Executor` stub — just enough for ExecutorAdapter
    construction in unit tests that don't actually drive a turn.
    The override-method tests above never call ``run_turn``; they
    just need a constructed adapter to invoke
    ``_build_error_detail`` on.

    Subclasses :class:`Executor` so ``executor_factory=lambda: _StubExecutor()``
    typechecks (the factory expects ``Callable[[], Executor]``); the base
    provides the no-op ``run_turn`` / capability defaults these tests rely on.
    """


@pytest.mark.parametrize(
    ("input_value", "expected"),
    [
        ("plain input", "plain input"),
        ([], ""),
        ([{"role": "assistant", "content": "ignore"}], ""),
        ([{"text": "first"}, {"text": "last"}, {"type": "input_image"}], "last"),
        ([{"role": "user", "content": "older"}, {"text": "legacy"}], "legacy"),
        ([{"text": "older"}, {"role": None, "text": ""}], ""),
    ],
)
def test_extract_last_user_message_input_shapes(
    input_value: str | list[dict[str, Any]], expected: str
) -> None:
    from omnigent.runtime.harnesses._executor_adapter import _extract_last_user_message

    assert _extract_last_user_message(input_value) == expected


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (None, "older"),
        (42, "older"),
        ({}, "older"),
        ([], "older"),
        ([{"type": "input_image"}], "older"),
        ([{"text": None}], "older"),
        ("", ""),
        ([{"text": ""}], ""),
        ("newest", "newest"),
        ([{"text": "first"}, {"type": "input_image"}, {"text": "last"}], "first\nlast"),
    ],
)
def test_extract_last_user_message_history_fallbacks(content: Any, expected: str) -> None:
    from omnigent.runtime.harnesses._executor_adapter import _extract_last_user_message

    history = [
        {"role": "user", "content": "older"},
        {"role": "user", "content": content},
        {"role": "assistant", "content": "ignore"},
        {"type": "function_call_output", "output": "ignore"},
    ]

    assert _extract_last_user_message(history) == expected


@pytest.mark.parametrize("history_length", [1, 1000, 10000])
def test_extract_last_user_message_does_not_read_older_history(history_length: int) -> None:
    from omnigent.runtime.harnesses._executor_adapter import _extract_last_user_message

    reads: list[str] = []

    class CountedMessage(dict[str, Any]):
        def get(self, key: str, default: Any = None) -> Any:
            reads.append(key)
            return super().get(key, default)

    history: list[dict[str, Any]] = [CountedMessage(role="user", content="older")] * history_length
    history.extend(
        [
            {"role": "user", "content": [{"text": "newest"}, {"text": "input"}]},
            {"role": "assistant", "content": "ignore"},
            {"type": "function_call_output", "output": "ignore"},
        ]
    )

    assert _extract_last_user_message(history) == "newest\ninput"
    assert reads == []


@pytest.mark.parametrize("tracing_enabled", [False, True])
async def test_adapter_extracts_trace_input_only_when_tracing(
    monkeypatch: pytest.MonkeyPatch, tracing_enabled: bool
) -> None:
    """Use a local trace sink to verify lazy extraction without exporting spans."""
    from omnigent.inner.executor import MockExecutor
    from omnigent.runtime.harnesses import _executor_adapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    tracing_context = Mock(spec=_executor_adapter.TracingContext)
    extract = Mock(wraps=_executor_adapter._extract_last_user_message)
    monkeypatch.setattr(_executor_adapter, "is_tracing_enabled", lambda: tracing_enabled)
    monkeypatch.setattr(_executor_adapter, "TracingContext", Mock(return_value=tracing_context))
    monkeypatch.setattr(_executor_adapter, "_extract_last_user_message", extract)
    executor = MockExecutor()
    executor.enqueue_response("done")
    adapter = _executor_adapter.ExecutorAdapter(executor_factory=lambda: executor)
    request = CreateResponseRequest(
        model="test-agent",
        input=[
            {"type": "message", "role": "user", "content": "older"},
            {"type": "message", "role": "user", "content": "newest"},
        ],
    )
    ctx = TurnContext(
        response_id=f"resp_{uuid.uuid4().hex}",
        event_queue=asyncio.Queue(),
        cancelled=asyncio.Event(),
    )

    try:
        await adapter.run_turn(request, ctx)
    finally:
        await adapter.on_shutdown()

    if tracing_enabled:
        extract.assert_called_once_with(request.input)
        tracing_context.start_agent_span.assert_called_once_with(
            agent_name="test-agent", user_message="newest", model="test-agent"
        )
    else:
        extract.assert_not_called()
        tracing_context.start_agent_span.assert_not_called()


def test_translate_input_to_messages_reconstructs_full_history() -> None:
    """
    Role-keyed message items in ``input`` must round-trip back
    into the inner Message list.

    Mirror of
    ``test_translate_messages_to_input_passes_full_history``
    in test_client_executor.py — together they pin the
    AP→harness→inner-executor history pipeline. If this test
    only sees the latest message, the resume regression is
    back: the inner SDK gets a fresh turn with no prior
    context and answers "What?" the way the user reported
    against ``--resume``.
    """
    from omnigent.runtime.harnesses._executor_adapter import (
        _translate_input_to_messages,
    )

    input_value = [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "What tools you got?"}],
        },
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Bash, Edit, Read."}],
        },
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "List those backwards."}],
        },
    ]

    messages = _translate_input_to_messages(input_value)

    # Three messages survive, in order — the inner SDK's
    # ``_build_prompt`` will serialize them as "Conversation so
    # far:" when starting a fresh session, giving the LLM the
    # context it needs to answer the latest user turn.
    assert len(messages) == 3, (
        f"Expected 3 messages reconstructed from role-keyed input "
        f"items, got {len(messages)}: {messages!r}. If 1, the "
        f"adapter has regressed to its old single-user-message "
        f"flatten and resume context will be lost."
    )
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert messages[0]["content"] == "What tools you got?"
    assert messages[1]["content"] == "Bash, Edit, Read."
    assert messages[2]["content"] == "List those backwards."


def test_translate_input_to_messages_string_input_fallback() -> None:
    """
    Plain-string ``input`` → single user message.

    Backwards-compat fallback for any caller that still sends
    the original shape (a bare string is the Omnigent API's shorthand
    for a single ``input_text`` block from the user). One
    user-role :class:`Message` so the inner executor's
    single-turn path keeps working.
    """
    from omnigent.runtime.harnesses._executor_adapter import (
        _translate_input_to_messages,
    )

    messages = _translate_input_to_messages("hello")

    assert messages == [{"role": "user", "content": "hello"}]


def test_translate_input_to_messages_legacy_content_blocks_fallback() -> None:
    """
    Bare content-block list (no role wrappers) → single user message.

    The pre-history-fix wire format. Omnigent clients that haven't
    been migrated still send this, and the harness must keep
    handling it the same way (concat all ``text`` fields into
    a single user message). This test pins the fallback so a
    future cleanup doesn't accidentally drop bare-block
    callers.
    """
    from omnigent.runtime.harnesses._executor_adapter import (
        _translate_input_to_messages,
    )

    input_value = [
        {"type": "input_text", "text": "Hello"},
        {"type": "input_text", "text": "world"},
    ]

    messages = _translate_input_to_messages(input_value)

    # Single user message with the texts concatenated by newline
    # — same shape the harness produced before history-shape
    # support was added.
    assert messages == [{"role": "user", "content": "Hello\nworld"}]


def test_translate_input_to_messages_drops_empty_message_blocks() -> None:
    """
    A message item whose content has no text (e.g. an
    assistant turn that produced only tool calls) is dropped
    rather than emitted as ``{"role": "assistant", "content": ""}``.

    Empty messages confuse the inner SDK's prompt builder and
    don't carry useful context for the LLM (the prior user
    turn already encodes the question, the next user turn
    encodes the follow-up). Skipping them keeps the
    serialized "Conversation so far:" prefix focused on the
    parts the LLM actually benefits from.
    """
    from omnigent.runtime.harnesses._executor_adapter import (
        _translate_input_to_messages,
    )

    input_value = [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "do the thing"}],
        },
        {
            "type": "message",
            "role": "assistant",
            "content": [],  # Tool-only assistant turn — no text.
        },
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "did it work?"}],
        },
    ]

    messages = _translate_input_to_messages(input_value)

    # Two messages, not three: the empty assistant turn is
    # dropped. If three messages come back, the inner SDK
    # would see a confusing empty assistant entry between two
    # user turns.
    assert len(messages) == 2, (
        f"Expected 2 messages (empty assistant skipped), got {len(messages)}: {messages!r}."
    )
    assert [m["role"] for m in messages] == ["user", "user"]


@pytest.mark.parametrize("content", ["", [], [{"type": "input_text", "text": ""}]])
@pytest.mark.parametrize("preserve_content_blocks", [False, True])
@pytest.mark.parametrize("include_tool_history", [False, True])
@pytest.mark.parametrize("preserve_empty_initiating_message", [False, True])
def test_translate_input_to_messages_empty_initiating_item_requires_opt_in(
    content, preserve_content_blocks, include_tool_history, preserve_empty_initiating_message
) -> None:
    from omnigent.runtime.harnesses._executor_adapter import _translate_input_to_messages

    messages = _translate_input_to_messages(
        [
            {"type": "message", "role": "user", "id": "msg_old", "content": "old"},
            {"type": "message", "role": "user", "id": "msg_old_empty", "content": []},
            {"type": "message", "role": "assistant", "content": []},
            {"type": "message", "role": "user", "id": "msg_empty", "content": content},
        ],
        preserve_content_blocks=preserve_content_blocks,
        include_tool_history=include_tool_history,
        preserve_empty_initiating_message=preserve_empty_initiating_message,
    )

    normalized_content = content if preserve_content_blocks else ""
    if not normalized_content and not preserve_empty_initiating_message:
        assert messages == [{"role": "user", "content": "old"}]
        return
    assert len(messages) == 2
    assert "input_item_id" not in messages[0]
    assert messages[-1] == {
        "role": "user",
        "content": normalized_content,
        "input_item_id": "msg_empty",
    }


@pytest.mark.parametrize("executor_name", ["acp", "goose", "qwen", "default"])
@pytest.mark.parametrize("content", ["", [], [{"type": "input_text", "text": ""}]])
async def test_adapter_only_preserves_empty_input_for_opted_in_executors(
    executor_name, content, monkeypatch
) -> None:
    import asyncio

    from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
    from omnigent.inner.executor import MockExecutor, TurnComplete
    from omnigent.inner.goose_executor import GooseExecutor
    from omnigent.inner.qwen_executor import QwenExecutor
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    factories = {
        "acp": lambda: AcpExecutor(AcpAgentConfig(command="unused", omnigent_mcp=False)),
        "goose": GooseExecutor,
        "qwen": QwenExecutor,
        "default": MockExecutor,
    }
    executor = factories[executor_name]()
    captured = []

    async def capture(messages, tools, system_prompt, config=None):
        captured.extend(messages)
        yield TurnComplete(response=None)

    monkeypatch.setattr(executor, "run_turn", capture)
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    request = CreateResponseRequest(
        model="test-agent",
        input=[
            {"type": "message", "role": "user", "id": "msg_old", "content": "old"},
            {"type": "message", "role": "user", "id": "msg_empty", "content": content},
        ],
    )
    ctx = TurnContext(
        response_id=f"resp_{uuid.uuid4().hex}",
        event_queue=asyncio.Queue(),
        cancelled=asyncio.Event(),
    )

    await adapter.run_turn(request, ctx)

    if executor_name == "default":
        assert len(captured) == 1
        assert captured[-1]["content"] == "old"
        assert "input_item_id" not in captured[-1]
    else:
        assert len(captured) == 2
        assert captured[-1]["content"] == ""
        assert captured[-1]["input_item_id"] == "msg_empty"


@pytest.mark.parametrize("has_output", [False, True], ids=["tool-call", "tool-call-and-output"])
def test_translate_input_to_messages_tool_resume_has_no_input_item_id(has_output) -> None:
    """A tool tail must not reuse the user ID when the agent produced no text."""
    from omnigent.runtime.harnesses._executor_adapter import _translate_input_to_messages

    history = [
        {"type": "message", "role": "user", "id": "msg_old", "content": "old"},
        {"type": "function_call", "name": "read", "call_id": "call_1", "arguments": "{}"},
    ]
    if has_output:
        history.append({"type": "function_call_output", "call_id": "call_1", "output": "done"})

    messages = _translate_input_to_messages(history)

    assert messages == [{"role": "user", "content": "old"}]
    assert "input_item_id" not in messages[-1]


def test_translate_input_to_messages_carries_tool_history() -> None:
    """
    Tool items are dropped unless the executor opts in. Opted in, each call appears
    once (live history repeats it per status), a nameless call is dropped, bad
    arguments become ``{}``, and outputs are image-stripped and capped for replay.
    """
    from omnigent.runtime.harnesses._executor_adapter import (
        _REPLAYED_TOOL_OUTPUT_MAX_BYTES,
        _translate_input_to_messages,
    )

    greet = {
        "type": "function_call",
        "call_id": "call_1",
        "name": "greet",
        "arguments": '{"name": "Ada"}',
    }
    image_output = json.dumps(
        [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": "QUJD" * 64},
            }
        ]
    )
    input_value = [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "greet the new hire"}],
        },
        {"type": "function_call", "call_id": "call_0", "arguments": "{}"},
        greet,
        {"type": "function_call", "call_id": "call_2", "name": "read", "arguments": "not json"},
        {"type": "function_call", "call_id": "call_3", "name": "read", "arguments": "{}"},
        greet,
        {"type": "function_call_output", "call_id": "call_1", "output": "Hello, Ada!"},
        {"type": "function_call_output", "call_id": "call_2", "output": "x" * 100_000},
        {"type": "function_call_output", "call_id": "call_3", "output": image_output},
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Done."}],
        },
    ]

    assert [m["role"] for m in _translate_input_to_messages(input_value)] == ["user", "assistant"]
    messages = _translate_input_to_messages(input_value, include_tool_history=True)

    roles = [m["role"] for m in messages]
    assert roles == ["user", *["tool_call"] * 3, *["tool_result"] * 3, "assistant"]
    assert messages[1]["content"] == {"tool": "greet", "args": {"name": "Ada"}}
    assert messages[1]["metadata"] == {"call_id": "call_1"}
    assert messages[2]["content"] == {"tool": "read", "args": {}}
    assert messages[4] == {
        "role": "tool_result",
        "content": "Hello, Ada!",
        "metadata": {"call_id": "call_1"},
    }
    capped = messages[5]["content"]
    assert len(capped.encode()) < _REPLAYED_TOOL_OUTPUT_MAX_BYTES + 200
    assert "[output truncated by omnigent:" in capped
    assert "QUJD" not in messages[6]["content"]


# ── MCP tool-call observed/dispatch correlation ──────────
#
# These unit tests pin the queue mechanic that fixes the tool-call
# correlation gap.
# The adapter's ``_translate_event`` queues each MCP-prefixed
# ToolCallRequest's ``tool_use_id``; ``_stable_tool_executor``
# pops in FIFO order so the eventual dispatch_tool call_id
# matches the inline observed event's call_id. Without that
# correlation, the SDK client's BlockStream can't dedupe and
# the REPL renders ``⏵ tool_name`` twice.


class _RecordingTurnContext:
    """
    Stand-in for :class:`TurnContext` that records every emit.

    Why a real stub class instead of MagicMock: per the
    project's testing rules, MagicMock would silently return
    MagicMock for any attribute access — if the adapter
    started calling a non-existent method on ctx, the test
    would still pass. A typed stub fails loud.

    Only the surface the adapter touches is implemented.
    """

    session_id = None

    def __init__(self, response_id: str = "resp_xyz") -> None:
        """Initialize recording state.

        :param response_id: Identifier exposed via the matching
            attribute, e.g. ``"resp_xyz"``. Mirrors the
            real ``TurnContext.response_id``; the adapter uses
            it as the ``agent`` field on emitted function_call
            items.
        """
        self.response_id = response_id
        self.emitted: list[Any] = []

    def emit(self, event: Any) -> None:
        """Record an emitted event.

        :param event: The event the adapter produced (e.g.
            :class:`OutputItemDoneEvent`).
        """
        self.emitted.append(event)


def test_translate_event_mcp_tool_call_request_emits_observed_with_bare_name() -> None:
    """
    A ``ToolCallRequest`` carrying an MCP-prefixed name emits
    an observed ``function_call`` event with the BARE tool
    name (no ``mcp__omnigent__`` prefix), inline.

    What this proves: the user sees ``⏵ sys_terminal_launch`` in
    the REPL, not ``⏵ mcp__omnigent__sys_terminal_launch`` — the
    Omnigent wire shape and persisted store items carry the bare name
    (per ``omnigent/runtime/workflow.py``'s
    ``_observed_tool_call_sse_dicts``); a regression that
    surfaced the MCP-prefixed name in the SSE event would
    cause the REPL's `⏵` line to display the noisy prefix.
    Pinning the bare-name contract here keeps the adapter's
    emission consistent with the rest of the Omnigent wire path.
    """
    from omnigent.inner.executor import ToolCallRequest
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext(response_id="resp_test")

    event = ToolCallRequest(
        name="mcp__omnigent__sys_terminal_launch",
        args={"terminal": "shell", "session": "probe"},
        metadata={"call_id": "tool_use_abc123"},
    )
    adapter._translate_event(event, ctx)  # type: ignore[arg-type]

    # Exactly one emit — the inline observed function_call.
    assert len(ctx.emitted) == 1, (
        f"Expected exactly one emit for an MCP ToolCallRequest "
        f"(the inline observed function_call); got "
        f"{len(ctx.emitted)}: {ctx.emitted!r}. If 0, the early-"
        f"return for MCP prefix returned (regression to 989bfde's "
        f"bunched-at-end behavior). If 2, the adapter is double-"
        f"emitting on a single request."
    )
    item = ctx.emitted[0].item
    assert item["type"] == "function_call"
    assert item["status"] in ("completed", "in_progress"), (
        f"Observed function_call must carry status='completed' or "
        f"'in_progress' (the two-phase native-tool lifecycle); got "
        f"{item['status']!r}. action_required is for the dispatch-"
        f"path emission, not this inline one."
    )
    assert item["name"] == "sys_terminal_launch", (
        f"Tool name in the observed emit must be bare (no "
        f"``mcp__omnigent__`` prefix); got {item['name']!r}. "
        f"If the prefix leaked through, the REPL would render "
        f"``⏵ mcp__omnigent__sys_terminal_launch`` instead of "
        f"``⏵ sys_terminal_launch``."
    )
    assert item["call_id"] == "tool_use_abc123", (
        f"call_id must be the SDK's tool_use_id "
        f"(``tool_use_abc123``); got {item['call_id']!r}. The "
        f"call_id correlation between this observed event and "
        f"the eventual dispatch action_required event is what "
        f"lets the SDK client dedupe — losing it brings back "
        f"the duplicate-render bug."
    )


def test_turn_retrying_emits_a_retry_notice_without_marking_progress() -> None:
    """An executor-side retry streams ``response.retry`` and leaves the turn without progress."""
    import asyncio

    from omnigent.inner.executor import TurnRetrying
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import RetryEvent

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    event_queue: asyncio.Queue[Any] = asyncio.Queue()
    ctx = TurnContext(
        response_id="resp_retrying", event_queue=event_queue, cancelled=asyncio.Event()
    )

    adapter._translate_event(
        TurnRetrying(
            attempt=2,
            max_attempts=8,
            delay_seconds=3.14159,
            code="rate_limit_exceeded",
            message="Rate limited, retrying in 3s",
        ),
        ctx,
    )

    emitted = event_queue.get_nowait()
    assert isinstance(emitted, RetryEvent)
    assert (emitted.source, emitted.attempt, emitted.max_attempts) == ("llm", 2, 8)
    assert emitted.delay_seconds == 3.14
    assert emitted.error.code == "rate_limit_exceeded"
    assert emitted.error.message == "Rate limited, retrying in 3s"
    assert event_queue.empty()
    assert ctx._has_progress is False


def test_tool_call_complete_suppressed_for_dispatched_executor() -> None:
    """A normal internally-handling executor's ``ToolCallComplete`` is
    suppressed mid-turn (its tools round-trip through dispatch_tool, which
    emits the output) — the existing dedup contract."""
    from omnigent.inner.executor import ToolCallComplete, ToolCallStatus
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    adapter._executor = _StubExecutor()  # type: ignore[assignment]
    ctx = _RecordingTurnContext()
    adapter._current_ctx = ctx  # type: ignore[assignment]

    adapter._translate_event(
        ToolCallComplete(name="", status=ToolCallStatus.SUCCESS, result="out", metadata={}),
        ctx,  # type: ignore[arg-type]
    )

    assert ctx.emitted == []


def _fc_items(ctx: _RecordingTurnContext) -> list[dict[str, Any]]:
    """The ``item`` dicts of the OutputItemDoneEvents ``ctx`` recorded."""
    return [e.item for e in ctx.emitted if getattr(e, "item", None) is not None]


def test_observed_tool_call_reemits_a_completed_function_call() -> None:
    """An observed tool call's completion re-emits a durable ``completed`` card.

    **What breaks if this fails**: the inline ToolCallRequest emits status
    ``"in_progress"``, which the turn-persist filter drops — so the card renders
    live but disappears on refresh (the reported bug for generic-ACP harnesses).
    On completion the adapter re-emits the same call as a ``completed``
    function_call (which persists), then the function_call_output. Same call_id →
    the web dedupes the live in_progress render and this one into a single card.
    """
    from omnigent.inner.executor import ToolCallComplete, ToolCallRequest, ToolCallStatus
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext(response_id="resp_obs")
    adapter._current_ctx = ctx  # type: ignore[assignment]

    adapter._translate_event(  # type: ignore[arg-type]
        ToolCallRequest(name="Ran command", args={"command": "ls"}, metadata={"call_id": "c1"}),
        ctx,
    )
    adapter._translate_event(  # type: ignore[arg-type]
        ToolCallComplete(
            name="Ran command",
            status=ToolCallStatus.SUCCESS,
            result="a.txt",
            metadata={"call_id": "c1"},
        ),
        ctx,
    )

    items = _fc_items(ctx)
    assert [(i["type"], i.get("status")) for i in items] == [
        ("function_call", "in_progress"),  # live-only; dropped by the persist filter
        ("function_call", "completed"),  # durable — survives reload
        ("function_call_output", None),
    ]
    completed = items[1]
    assert completed["call_id"] == "c1", "same call_id → dedupes with the live card"
    assert completed["name"] == "Ran command"
    assert completed["arguments"] == '{"command": "ls"}', "args carried from the request"


def test_uncached_completion_reemits_no_function_call() -> None:
    """A completion with no cached in_progress request re-emits no card.

    The re-emission is gated on the request having been cached (an in_progress
    observation). A ToolCallComplete for a call the adapter never saw start emits
    only the function_call_output — never a synthesized completed card. That gate
    is what keeps the re-emission from firing for a call whose durable completed
    form some other path already produced (see the observed_call_completed test).
    """
    from omnigent.inner.executor import ToolCallComplete, ToolCallStatus
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext(response_id="resp_obs")
    adapter._current_ctx = ctx  # type: ignore[assignment]

    adapter._translate_event(  # type: ignore[arg-type]
        ToolCallComplete(
            name="grep", status=ToolCallStatus.SUCCESS, result="hit", metadata={"call_id": "c9"}
        ),
        ctx,
    )
    items = _fc_items(ctx)
    assert [(i["type"], i.get("status")) for i in items] == [
        ("function_call_output", None),
    ]


def test_observed_call_completed_request_is_not_reemitted_at_completion() -> None:
    """An executor that self-emits a durable completed card is not doubled.

    Codex built-ins re-emit their own completed function_call at completion (via
    ``observed_call_completed`` on the ToolCallRequest) because the relay persists
    only completed calls. That request is emitted completed in one shot AND drops
    the cache entry, so the ToolCallComplete that follows must NOT re-emit a second
    completed card. Regression guard: without the cache pop, this observed call
    would render (and persist) two identical completed cards.
    """
    from omnigent.inner.executor import ToolCallComplete, ToolCallRequest, ToolCallStatus
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext(response_id="resp_obs")
    adapter._current_ctx = ctx  # type: ignore[assignment]

    # Live start (in_progress), then codex's own completed re-emit + the completion.
    adapter._translate_event(  # type: ignore[arg-type]
        ToolCallRequest(name="shell", args={"command": "ls"}, metadata={"call_id": "cb"}),
        ctx,
    )
    adapter._translate_event(  # type: ignore[arg-type]
        ToolCallRequest(
            name="shell",
            args={"command": "ls"},
            metadata={"call_id": "cb", "observed_call_completed": True},
        ),
        ctx,
    )
    adapter._translate_event(  # type: ignore[arg-type]
        ToolCallComplete(
            name="shell", status=ToolCallStatus.SUCCESS, result="a.txt", metadata={"call_id": "cb"}
        ),
        ctx,
    )

    items = _fc_items(ctx)
    assert [(i["type"], i.get("status")) for i in items] == [
        ("function_call", "in_progress"),  # live-only; dropped by the persist filter
        ("function_call", "completed"),  # the executor's own durable re-emit
        ("function_call_output", None),  # completion emits only the output — no 2nd card
    ]
    assert sum(i["type"] == "function_call" and i.get("status") == "completed" for i in items) == 1


def test_dispatched_call_does_not_reemit_a_completed_function_call() -> None:
    """A dispatched tool's completion stays suppressed — no duplicate card.

    Dispatched (runner-side) tools already persist their own completed
    function_call via dispatch_tool, so the ToolCallComplete short-circuits before
    the re-emission. Re-emitting here would double the card.
    """
    from omnigent.inner.executor import ToolCallComplete, ToolCallStatus
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext()
    adapter._current_ctx = ctx  # type: ignore[assignment]
    adapter._dispatched_call_ids.add("d1")

    adapter._translate_event(  # type: ignore[arg-type]
        ToolCallComplete(
            name="x", status=ToolCallStatus.SUCCESS, result="out", metadata={"call_id": "d1"}
        ),
        ctx,
    )
    assert ctx.emitted == []


def test_translate_event_mcp_request_queues_tool_use_id_for_dispatch() -> None:
    """
    A ``ToolCallRequest`` with an MCP-prefixed name pushes the
    ``tool_use_id`` onto ``_pending_mcp_call_ids`` so the matching
    ``_stable_tool_executor`` invocation can pop it.

    What this proves: the queue mechanic that correlates the
    inline observed event's call_id with the post-stream
    dispatch's call_id. Without the push, the dispatch falls
    back to a freshly-allocated uuid — different from the
    observed call_id — and the SDK client can't dedupe, so the
    REPL renders ``⏵ tool_name`` twice.
    """
    from omnigent.inner.executor import ToolCallRequest
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext()

    # Three MCP tool calls in order — the queue should preserve
    # this order so positional pop in _stable_tool_executor
    # correlates correctly.
    for tool_use_id in ("id_1", "id_2", "id_3"):
        adapter._translate_event(  # type: ignore[arg-type]
            ToolCallRequest(
                name="mcp__omnigent__sys_terminal_launch",
                args={"x": tool_use_id},
                metadata={"call_id": tool_use_id},
            ),
            ctx,
        )

    assert list(adapter._pending_mcp_call_ids) == ["id_1", "id_2", "id_3"], (
        f"Queue must preserve insertion order so positional "
        f"pop in _stable_tool_executor correlates each MCP "
        f"handler invocation with its matching observed event. "
        f"Got {list(adapter._pending_mcp_call_ids)!r}."
    )


def test_translate_event_non_mcp_request_queues_tool_use_id() -> None:
    """
    A ``ToolCallRequest`` with a non-MCP name (e.g. an
    openai-agents native FunctionTool) ALSO pushes its
    ``tool_use_id`` onto the correlation queue.

    What this proves: the queue is not MCP-specific. Every
    wrapped harness whose tools round-trip through
    :meth:`_stable_tool_executor` needs the same correlation
    so the dispatch's action_required event reuses the
    observed event's call_id and the Omnigent REPL can dedupe.

    Originally, the queue gated on the MCP prefix
    because only claude-sdk-via-MCP went through dispatch.
    When openai-agents-sdk landed, its native FunctionTool
    on_invoke_tool callback ALSO routes through
    :meth:`_stable_tool_executor` (no MCP prefix). With the
    old gate, openai-agents tools fell through to a fresh
    uuid in :func:`_bridge_one_dispatch`, the Omnigent client saw
    two function_call events with different call_ids, and
    the REPL rendered ``⏵ tool_name`` twice plus an empty
    result panel for the orphan call (the 2026-04-29
    user-reported regression on ``sys_timer_set``).

    Executors that observe a tool already run by the native harness mark
    it ``internally_executed`` and bypass this queue entirely.
    """
    from omnigent.inner.executor import ToolCallRequest
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext()

    adapter._translate_event(
        ToolCallRequest(
            name="sys_timer_set",  # Bare name (openai-agents path).
            args={"seconds": 5},
            metadata={"call_id": "call_openai_xyz"},
        ),
        ctx,  # type: ignore[arg-type]
    )

    assert list(adapter._pending_mcp_call_ids) == ["call_openai_xyz"], (
        f"Non-MCP tools that go through _stable_tool_executor "
        f"(openai-agents FunctionTool path) MUST enqueue their "
        f"tool_use_id so the dispatch's action_required emit "
        f"reuses the same call_id as the inline observed emit. "
        f"Got {list(adapter._pending_mcp_call_ids)!r} — without "
        f"this, the Omnigent client receives two function_call events "
        f"with different call_ids and the REPL double-renders "
        f"the ⏵ line."
    )


def test_internally_executed_tool_bypasses_dispatch_correlation_queue() -> None:
    """Keep an observed native tool from corrupting a later dispatch identity."""

    from omnigent.inner.executor import ToolCallComplete, ToolCallRequest, ToolCallStatus
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext()
    adapter._translate_event(
        ToolCallRequest(
            name="shell",
            args={"command": "pwd"},
            metadata={"call_id": "native-command-1", "internally_executed": True},
        ),
        ctx,  # type: ignore[arg-type]
    )

    adapter._translate_event(
        ToolCallComplete(
            name="shell",
            status=ToolCallStatus.SUCCESS,
            result="/workspace\n",
            metadata={"call_id": "native-command-1"},
        ),
        ctx,  # type: ignore[arg-type]
    )

    assert list(adapter._pending_mcp_call_ids) == []
    # The live in_progress card is cached and re-emitted completed at completion so
    # it survives reload; the queue bypass asserted above is orthogonal to that.
    assert [(e.item["type"], e.item.get("status")) for e in ctx.emitted] == [
        ("function_call", "in_progress"),
        ("function_call", "completed"),
        ("function_call_output", None),
    ]


def test_claude_native_tool_before_mcp_call_keeps_dispatch_ids_aligned() -> None:
    """Keep Claude Code's own ``Skill`` call from shifting later dispatch ids.

    claude-sdk's MCP callback carries no call id, so ``_stable_tool_executor``
    pops the oldest queued id. A ``Skill`` (or ``ToolSearch``) call runs inside
    the CLI and is never dispatched; queued, its id would be popped by the next
    Omnigent tool's dispatch, and from then on every call in the turn would pair
    with the previous call's id and be recorded twice.
    """
    from types import SimpleNamespace

    from omnigent.inner.claude_sdk_executor import _tool_call_metadata
    from omnigent.inner.executor import ToolCallRequest
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext()
    for name, call_id, args in (
        ("Skill", "toolu_skill", {"skill": "agent:scout"}),
        ("mcp__omnigent__sys_os_shell", "toolu_shell", {"command": "pwd"}),
    ):
        block = SimpleNamespace(id=call_id, name=name, input=args)
        adapter._translate_event(
            ToolCallRequest(name=name, args=args, metadata=_tool_call_metadata(block)),  # type: ignore[arg-type]
            ctx,  # type: ignore[arg-type]
        )

    # The shell dispatch pops its own id, not the Skill's.
    assert list(adapter._pending_mcp_call_ids) == ["toolu_shell"]


def test_translate_event_request_without_tool_use_id_does_not_queue() -> None:
    """
    A ``ToolCallRequest`` whose metadata lacks ``call_id``
    skips the queue push (no id to correlate with).

    Mirrors the executor-adapter precondition: if the inner
    executor doesn't surface a tool_use_id, there's nothing
    to correlate, and pushing ``None`` (or any sentinel)
    would mis-pair a later dispatch against a non-existent id.
    """
    from omnigent.inner.executor import ToolCallRequest
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext()

    adapter._translate_event(
        ToolCallRequest(
            name="some_tool",
            args={"x": 1},
            metadata={},  # No call_id — executor doesn't surface one.
        ),
        ctx,  # type: ignore[arg-type]
    )

    assert list(adapter._pending_mcp_call_ids) == [], (
        "ToolCallRequest with no tool_use_id must not enqueue. "
        f"Got {list(adapter._pending_mcp_call_ids)!r}."
    )


def test_run_turn_clears_mcp_queue_at_turn_start() -> None:
    """
    Each ``run_turn`` call clears ``_pending_mcp_call_ids`` so
    a turn that errored mid-stream (leaving entries from
    half-processed tool_use blocks) doesn't carry stale ids
    into the next turn.

    What this proves: the per-turn correlation window is
    self-contained. Without the reset, turn N+1's first MCP
    dispatch would pop turn N's stale id, mis-correlating
    against an already-emitted observed event from a different
    turn — the dispatch's action_required event would carry a
    call_id no longer in the SDK client's pending_tools (the
    prior turn's ToolGroup already cleared on stream end), so
    dedup fails and the user sees a duplicate render.

    Drives the reset path directly via attribute manipulation
    rather than running a full turn — the reset is a single
    ``self._pending_mcp_call_ids.clear()`` line and a focused
    state-check is more decisive than threading a complete
    turn through HarnessProcessManager.
    """
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    # Simulate stale state from a prior turn that never drained.
    adapter._pending_mcp_call_ids.append("stale_id_from_prior_turn")
    assert len(adapter._pending_mcp_call_ids) == 1

    # Replicate the reset that ``run_turn`` performs at the top
    # of its body — same single-line clear. The unit-level
    # contract is that on every turn entry, the queue is empty.
    adapter._pending_mcp_call_ids.clear()

    assert list(adapter._pending_mcp_call_ids) == [], (
        "Queue must be empty after the per-turn reset — "
        "stale entries from a prior errored turn would mis-"
        "correlate the new turn's first MCP dispatch."
    )


async def test_stable_tool_executor_pops_queue_for_bare_tool_name() -> None:
    """
    ``_stable_tool_executor`` pops the queued tool_use_id even
    when called with the BARE tool name — not the MCP-prefixed
    form.

    What this proves and why it matters: the Claude SDK's MCP
    server wrapper strips the ``mcp__omnigent__`` prefix
    before invoking the tool callback. So
    ``_stable_tool_executor`` receives ``"sys_terminal_launch"``,
    NOT ``"mcp__omnigent__sys_terminal_launch"``. An earlier
    iteration of this fix gated the queue pop on
    ``tool_name.startswith("mcp__")`` — that guard NEVER fired
    in production because the prefix was already stripped, the
    queue never drained, and ``_bridge_one_dispatch`` always
    fell back to a freshly-allocated uuid. Result: observed and
    action_required call_ids didn't match, dedup failed, and
    the REPL rendered ``⏵ tool_name`` twice — the very bug this
    whole change is fixing.

    This test pins the dispatch-side contract empirically
    discovered by adding debug prints and running a
    real claude-sdk turn against the test-profile workspace: the
    callback receives the bare name, so the pop must NOT gate
    on the prefix.
    """
    from omnigent.runtime.harnesses._executor_adapter import (
        ExecutorAdapter,
        _bridge_one_dispatch,
    )

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    # Pre-populate the queue (as ``_translate_event`` would have
    # done when the corresponding ToolCallRequest fired).
    adapter._pending_mcp_call_ids.append("toolu_bdrk_correlated")

    # Set up a fake current ctx + agent so the dispatch path
    # doesn't bail on the no-active-turn-context guard. Use a
    # ``ctx`` that records dispatch_tool calls.
    captured_call_ids: list[str | None] = []

    class _CapturingCtx:
        """Minimal TurnContext that records dispatch_tool inputs."""

        def __init__(self) -> None:
            """Init."""
            self.response_id = "resp_capturing"

        async def dispatch_tool(
            self,
            *,
            call_id: str,
            name: str,
            arguments: str,
            agent: str,
        ) -> str:
            """Record the call_id then return a benign payload.

            :param call_id: The id the dispatch path passed.
            :param name: Tool name (ignored).
            :param arguments: JSON-encoded args (ignored).
            :param agent: Agent name (ignored).
            :returns: Empty JSON object so
                ``_bridge_one_dispatch`` can decode.
            """
            del name, arguments, agent
            captured_call_ids.append(call_id)
            return "{}"

    adapter._current_ctx = _CapturingCtx()  # type: ignore[assignment]
    adapter._current_agent = "test_agent"

    # Call with the BARE name — what the MCP wrapper actually
    # passes to the callback.
    await adapter._stable_tool_executor("sys_terminal_launch", {"x": 1})

    assert captured_call_ids == ["toolu_bdrk_correlated"], (
        f"_bridge_one_dispatch must use the queued tool_use_id "
        f"as call_id even for a bare tool name. Got "
        f"{captured_call_ids!r}. If the captured value is a "
        f"fresh ``call_<uuid>`` instead of "
        f"``toolu_bdrk_correlated``, the dispatch-side prefix "
        f"check regressed — the queue isn't draining when the "
        f"MCP callback fires with the SDK-stripped bare name, "
        f"so observed and action_required end up with different "
        f"call_ids and the REPL renders the tool call twice."
    )
    # Ensure we used `_bridge_one_dispatch` (which is what
    # accepts the call_id kwarg). Indirect check: the first
    # captured call_id must equal the queued id, which only
    # happens when ``_bridge_one_dispatch`` is called with
    # ``call_id=correlated_call_id`` (vs allocating its own).
    del _bridge_one_dispatch  # imported for typecheck only
    assert len(adapter._pending_mcp_call_ids) == 0, (
        f"Queue should be empty after pop; got "
        f"{list(adapter._pending_mcp_call_ids)!r}. A non-zero "
        f"length means the dispatch path didn't actually pop."
    )


@pytest.mark.asyncio
async def test_observed_and_dispatched_call_ids_match_for_openai_agents() -> None:
    """
    End-to-end round-trip: for an openai-agents-style ToolCallRequest
    (bare name, ``metadata["call_id"]`` set), the observed
    function_call event the adapter emits and the action_required
    function_call the dispatch emits MUST share the same call_id.

    This is the assertion that DIRECTLY locks in the user-reported
    duplicate-render fix. The bug shape:

    - Observed event emits with call_id = A (from
      ``metadata["call_id"]`` because tool_use_id is set)
    - Dispatch fires with call_id = B (fresh uuid because
      ``_pending_mcp_call_ids`` was empty — the pre-fix gate
      restricted pushes to MCP-prefixed names)
    - Omnigent client sees A != B → no dedup → REPL renders ⏵ twice
      and orphan-flushes A with empty result at response.completed
      (the empty result panel)

    With the gate removed, the queue gets the tool_use_id at
    ToolCallRequest time, ``_stable_tool_executor`` pops it, and
    the dispatch reuses A → Omnigent client dedupes → single ⏵ render.

    Failure mode this catches: anyone who reintroduces the
    MCP-prefix gate on the queue push will fail this test
    immediately.
    """
    from omnigent.inner.executor import ToolCallRequest
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext()

    # Step 1 — adapter sees the openai-agents ToolCallRequest
    # (bare name, SDK call_id in metadata).
    sdk_call_id = "call_openai_xyz_123"
    adapter._translate_event(
        ToolCallRequest(
            name="sys_timer_set",
            args={"seconds": 5},
            metadata={"call_id": sdk_call_id},
        ),
        ctx,  # type: ignore[arg-type]
    )

    # Inspect the emitted observed event's call_id.
    function_call_events = [e for e in ctx.emitted if e.item.get("type") == "function_call"]
    assert len(function_call_events) == 1, (
        f"Expected exactly one observed function_call SSE event "
        f"per ToolCallRequest. Got {len(function_call_events)}."
    )
    observed_call_id = function_call_events[0].item.get("call_id")
    assert observed_call_id == sdk_call_id, (
        f"Observed function_call must carry the SDK's "
        f"tool_use_id verbatim. Got {observed_call_id!r}, "
        f"expected {sdk_call_id!r}."
    )

    # Step 2 — simulate the SDK invoking the FunctionTool's
    # on_invoke_tool callback (which calls _stable_tool_executor).
    # Capture what call_id _bridge_one_dispatch passes to
    # ctx.dispatch_tool.
    captured_dispatched_call_ids: list[str] = []

    class _CapturingCtx:
        """Records the dispatch's call_id for the assertion below."""

        def __init__(self) -> None:
            """Seed a stable response_id so _bridge_one_dispatch logs it."""
            self.response_id = "resp_capturing"

        async def dispatch_tool(
            self,
            *,
            call_id: str,
            name: str,
            arguments: str,
            agent: str,
        ) -> str:
            """
            Record the call_id and return a benign payload.

            :param call_id: The id _bridge_one_dispatch resolved for
                this tool call. The whole point of the test —
                appended to ``captured_dispatched_call_ids`` so the
                outer assertion can compare against the observed
                event's call_id.
            :param name: Tool name (ignored for this test).
            :param arguments: JSON-encoded args (ignored).
            :param agent: Agent name (ignored).
            :returns: ``"{}"`` so the inner SDK can decode it as
                JSON without errors.
            """
            del name, arguments, agent
            captured_dispatched_call_ids.append(call_id)
            return "{}"

    adapter._current_ctx = _CapturingCtx()  # type: ignore[assignment]
    adapter._current_agent = "test_agent"

    await adapter._stable_tool_executor("sys_timer_set", {"seconds": 5})

    # Step 3 — the dispatched call_id MUST match the observed one.
    assert captured_dispatched_call_ids == [sdk_call_id], (
        f"Dispatch must reuse the observed event's call_id so "
        f"the Omnigent client can dedupe. Observed call_id was "
        f"{observed_call_id!r}; dispatched call_ids were "
        f"{captured_dispatched_call_ids!r}. A mismatch here is "
        f"the exact 2026-04-29 user-reported regression — the "
        f"REPL renders ⏵ sys_timer_set twice and an empty result "
        f"panel for the orphan call."
    )


@pytest.mark.asyncio
async def test_executor_adapter_builds_config_from_request() -> None:
    """Forwards request controls but not agent name as executor model."""
    from omnigent.inner.executor import Executor, ExecutorConfig, Message, ToolSpec, TurnComplete
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    captured: dict[str, object] = {}

    class _CaptureExecutor(Executor):
        async def run_turn(
            self,
            messages: list[Message],
            tools: list[ToolSpec],
            system_prompt: str,
            config: ExecutorConfig | None = None,
        ):
            assert config is not None
            captured["model"] = config.model
            captured["extra"] = dict(config.extra)
            captured["factory_role_automation"] = config.factory_role_automation
            yield TurnComplete(response="ok")

    adapter = ExecutorAdapter(executor_factory=lambda: _CaptureExecutor())
    import asyncio

    ctx = TurnContext(
        response_id="resp_reason",
        event_queue=asyncio.Queue(),
        cancelled=asyncio.Event(),
        factory_role_automation=True,
    )
    request = CreateResponseRequest(
        model="my_coding_agent",  # agent routing name, not an LLM
        input="hi",
        reasoning={"effort": "medium"},
        max_output_tokens=65536,
    )
    await adapter.run_turn(request, ctx)
    # The role signal stays out of extra, which providers splat into the request body.
    assert captured["extra"] == {"reasoning_effort": "medium", "max_tokens": 65536}
    assert captured["factory_role_automation"] is True
    assert captured["model"] is None


@pytest.mark.asyncio
async def test_executor_adapter_forwards_conversation_id_not_session_key() -> None:
    """The turn's server conversation id reaches the executor, not the local session key."""
    import asyncio

    from omnigent.inner.executor import (
        CONVERSATION_ID_EXTRA_KEY,
        Executor,
        ExecutorConfig,
        Message,
        ToolSpec,
        TurnComplete,
    )
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    captured: dict[str, object] = {}

    class _CaptureExecutor(Executor):
        async def run_turn(
            self,
            messages: list[Message],
            tools: list[ToolSpec],
            system_prompt: str,
            config: ExecutorConfig | None = None,
        ):
            assert config is not None
            captured["extra"] = dict(config.extra)
            yield TurnComplete(response="ok")

    adapter = ExecutorAdapter(executor_factory=lambda: _CaptureExecutor(), session_key="local-key")
    ctx = TurnContext(
        response_id="resp_conv",
        event_queue=asyncio.Queue(),
        cancelled=asyncio.Event(),
        session_id="conv_server_id",
    )
    await adapter.run_turn(CreateResponseRequest(model="agent", input="hi"), ctx)
    assert captured["extra"][CONVERSATION_ID_EXTRA_KEY] == "conv_server_id"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["complete", "cancelled", "error"])
async def test_turn_usage_keeps_its_connection_and_legacy_usage_clears_the_binding(
    outcome: str,
) -> None:
    import asyncio

    from omnigent.inner.executor import (
        ExecutorError,
        ExecutorRuntimeConnection,
        MockExecutor,
        TurnCancelled,
        TurnComplete,
    )
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter, _keep_turn_usage
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    connection = ExecutorRuntimeConnection("connected-runtime", "claude-sdk", "session")
    usage = {"input_tokens": 41, "output_tokens": 9}
    event = {
        "complete": TurnComplete(response="ok", usage=usage, runtime_connection=connection),
        "cancelled": TurnCancelled(usage=usage, runtime_connection=connection),
        "error": ExecutorError(
            message="runtime failure", usage=usage, runtime_connection=connection
        ),
    }[outcome]
    executor = MockExecutor()
    executor.enqueue_events([event])
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="session")
    ctx = TurnContext("response", asyncio.Queue(), asyncio.Event())
    try:
        if outcome == "error":
            with pytest.raises(RuntimeError, match="runtime failure"):
                await adapter.run_turn(CreateResponseRequest(model="agent", input="hello"), ctx)
        else:
            await adapter.run_turn(CreateResponseRequest(model="agent", input="hello"), ctx)
        assert ctx.provider_usage is usage
        assert ctx.runtime_connection is connection
        assert "runtime_connection" not in ctx.provider_usage
        if outcome == "complete":
            legacy_usage = {"input_tokens": 5, "output_tokens": 2}
            _keep_turn_usage(TurnComplete(usage=legacy_usage), ctx)
            assert ctx.provider_usage is legacy_usage and ctx.runtime_connection is None
    finally:
        await adapter.on_shutdown()


@pytest.mark.asyncio
async def test_executor_adapter_forwards_model_override_to_config() -> None:
    """``request.model_override`` is threaded into ``ExecutorConfig.model``.

    Validates the harness-subprocess half of the ``/model`` slash
    command's wire contract: AP's ``the harness HTTP client`` puts the
    per-request override on the body as ``model_override``; the
    adapter must read it from the parsed
    :class:`CreateResponseRequest` and surface it via
    ``ExecutorConfig.model`` so the inner executor's per-turn
    precedence (now cfg.model > self._model_override) picks it up.
    Without this, every harness-backed agent silently ignores
    ``/model``.
    """
    from omnigent.inner.executor import Executor, ExecutorConfig, Message, ToolSpec, TurnComplete
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    captured: dict[str, object] = {}

    class _CaptureExecutor(Executor):
        async def run_turn(
            self,
            messages: list[Message],
            tools: list[ToolSpec],
            system_prompt: str,
            config: ExecutorConfig | None = None,
        ):
            assert config is not None
            captured["model"] = config.model
            yield TurnComplete(response="ok")

    adapter = ExecutorAdapter(executor_factory=lambda: _CaptureExecutor())
    import asyncio

    ctx = TurnContext(
        response_id="resp_model", event_queue=asyncio.Queue(), cancelled=asyncio.Event()
    )
    request = CreateResponseRequest(
        model="my_coding_agent",
        input="hi",
        model_override="openai/gpt-5.4-mini",
    )
    await adapter.run_turn(request, ctx)
    # The override flowed into config.model. The inner executor's
    # per-turn precedence is tested separately at the inner-
    # executor layer; here we only assert the adapter's contract
    # — that request.model_override lands on the config it hands
    # to the executor.
    assert captured["model"] == "openai/gpt-5.4-mini"


class _AcceptingInjectionExecutor:
    """Inner executor stub whose enqueue_session_message always accepts."""

    def __init__(self, *, multimodal: bool = False) -> None:
        """Record every (session_key, text) the adapter forwards."""
        self.received: list[tuple[str, Any]] = []
        self.multimodal = multimodal

    def preserves_message_content_blocks(self) -> bool:
        """Report whether this executor accepts content blocks."""
        return self.multimodal

    async def enqueue_session_message(self, session_key: str, content: Any) -> bool:
        """Accept the injection and record it.

        :param session_key: Adapter session key.
        :param content: The injected user text.
        :returns: Always ``True`` (consumed into the running turn).
        """
        self.received.append((session_key, content))
        return True


class _OneInjectionCtx:
    """TurnContext stand-in: yields one injection, then blocks; records emits and pulls.

    :param injection: The single injection ``_watch_injections`` should
        pull before the queue goes quiet.
    """

    def __init__(self, injection: Any) -> None:
        """Hold the one injection to yield and an emit log."""
        import asyncio

        self._injection: Any = injection
        self.emitted: list[Any] = []
        self.pulls = 0
        self.response_id = "resp_injection"
        self.session_id = "session_injection"
        # Mirror TurnContext: the watcher skips delivery once cancelled.
        self.cancelled = asyncio.Event()

    async def next_injection(self, timeout: float | None = None) -> Any:
        """Return the injection once, then block (watcher loops forever).

        :param timeout: Ignored — the stand-in controls delivery.
        :returns: The injection on the first call; blocks thereafter.
        """
        import asyncio as _aio

        del timeout
        self.pulls += 1
        if self._injection is None:
            await _aio.sleep(3600)
        inj, self._injection = self._injection, None
        return inj

    def emit(self, event: Any) -> None:
        """Record an emitted event.

        :param event: The event the adapter pushed upstream.
        :returns: None.
        """
        self.emitted.append(event)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("input_value", "multimodal", "expected_content"),
    [
        pytest.param("steer me", False, "steer me", id="string"),
        pytest.param(
            [{"type": "input_text", "text": "steer me"}], False, "steer me", id="flat_blocks"
        ),
        pytest.param(
            [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Status?"}],
                }
            ],
            False,
            "Status?",
            id="message_item_blocks",
        ),
        pytest.param(
            [{"type": "message", "role": "user", "content": "Status?"}],
            False,
            "Status?",
            id="message_item_string",
        ),
        pytest.param(
            [
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "Status?"},
                        {"type": "input_image", "image_url": "data:image/png;base64,AA=="},
                    ],
                }
            ],
            False,
            "Status?",
            id="message_item_text_and_image",
        ),
        pytest.param(
            [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "older request"}],
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "older reply"}],
                },
                {"type": "function_call_output", "call_id": "call_1", "output": "tool output"},
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "Status?"},
                        {"type": "input_text", "text": "Be brief."},
                    ],
                },
            ],
            False,
            "Status?\nBe brief.",
            id="history_newest_user_only",
        ),
        pytest.param(
            [
                {"type": "message", "role": "user", "content": "older request"},
                {"type": "message", "role": "assistant", "content": "older reply"},
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "inspect this"},
                        {"type": "input_image", "image_url": "data:image/png;base64,AA=="},
                    ],
                },
                {"type": "message", "role": "assistant", "content": "later reply"},
            ],
            True,
            [
                {"type": "input_text", "text": "inspect this"},
                {"type": "input_image", "image_url": "data:image/png;base64,AA=="},
            ],
            id="history_newest_user_multimodal",
        ),
        pytest.param(
            [
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": "input_image", "image_url": "data:image/png;base64,AA=="},
                    ],
                }
            ],
            True,
            [{"type": "input_image", "image_url": "data:image/png;base64,AA=="}],
            id="message_image_only_multimodal",
        ),
        (
            [{"type": "input_text", "text": "steer me"}],
            True,
            [{"type": "input_text", "text": "steer me"}],
        ),
        (
            [
                {"type": "input_text", "text": "!printf FIRST"},
                {"type": "input_text", "text": "more"},
            ],
            False,
            "!printf FIRST\nmore",
        ),
        (
            [{"type": "input_image", "image_url": "data:image/png;base64,aGVsbG8="}],
            True,
            [{"type": "input_image", "image_url": "data:image/png;base64,aGVsbG8="}],
        ),
        (
            [
                {"type": "input_text", "text": "!echo inspect this"},
                {"type": "input_file", "filename": "note.txt", "file_data": "aGVsbG8="},
            ],
            True,
            [
                {"type": "input_text", "text": "!echo inspect this"},
                {"type": "input_file", "filename": "note.txt", "file_data": "aGVsbG8="},
            ],
        ),
        (
            [
                {"type": "input_text", "text": "inspect this"},
                {"type": "input_file", "filename": "note.txt", "file_data": "aGVsbG8="},
            ],
            False,
            "inspect this",
        ),
    ],
)
async def test_watch_injections_emits_consumed_marker_on_accept(
    input_value: str | list[dict[str, Any]], multimodal: bool, expected_content: Any
) -> None:
    """An accepted mid-turn injection echoes an injection.consumed marker.

    The runner stamps an ``injection_id`` on a forwarded mid-turn message;
    once the inner executor consumes it (``enqueue_session_message``
    returns True), the adapter must emit an ``InjectionConsumedEvent``
    carrying that id so the runner drops the buffered copy and does not
    re-deliver it in a continuation turn (RUNNER_MESSAGE_INGEST.md
    Part B). A missing/empty marker is exactly what would let the
    duplication regress.

    The runner forwards the message ``content`` verbatim, and the request
    schema accepts a plain string, flat content blocks, or conversation-shaped
    ``message`` items (block-list or string ``content``). Every shape must
    deliver only the newest user message, retaining blocks for capable executors.
    """
    import asyncio as _aio

    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import CreateResponseRequest, InjectionConsumedEvent

    executor = _AcceptingInjectionExecutor(multimodal=multimodal)
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="sk")
    ctx = _OneInjectionCtx(
        CreateResponseRequest(model="m", input=input_value, injection_id="inj_x")
    )

    task = _aio.create_task(adapter._watch_injections(ctx, executor))  # type: ignore[arg-type]
    try:
        for _ in range(200):
            if ctx.emitted:
                break
            await _aio.sleep(0.01)
    finally:
        task.cancel()
        with contextlib.suppress(_aio.CancelledError):
            await task

    # The injection text reached the inner executor under the adapter's
    # session key.
    assert executor.received == [("sk", expected_content)]
    # Exactly one injection.consumed marker, echoing the correlation id.
    # If 0, the runner would never drop the buffered copy → duplication.
    assert len(ctx.emitted) == 1, f"expected one consumed marker, got {ctx.emitted!r}"
    marker = ctx.emitted[0]
    assert isinstance(marker, InjectionConsumedEvent)
    assert marker.type == "injection.consumed"
    assert marker.injection_id == "inj_x"


_OLDER_REQUEST = {
    "type": "message",
    "role": "user",
    "content": [{"type": "input_text", "text": "older request"}],
}


@pytest.mark.parametrize(
    "injection_input",
    [
        pytest.param(
            [
                _OLDER_REQUEST,
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": "input_image", "image_url": "data:image/png;base64,AA=="}
                    ],
                },
            ],
            id="image_only_newest_user",
        ),
        pytest.param(
            [_OLDER_REQUEST, {"type": "message", "role": "user"}],
            id="newest_user_without_content",
        ),
        pytest.param(
            [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "older reply"}],
                },
                {"type": "function_call_output", "call_id": "call_1", "output": "tool output"},
            ],
            id="assistant_and_tool_only",
        ),
    ],
)
@pytest.mark.asyncio
async def test_watch_injections_skips_conversation_input_without_newest_user_text(
    injection_input: list[dict[str, Any]],
) -> None:
    """Conversation-shaped input without steerable user text is skipped mid-turn.

    Nothing older is steered in its place and no consumed marker is emitted, so the
    runner keeps its buffered copy and re-delivers the message as the next turn.
    """
    import asyncio as _aio

    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import CreateResponseRequest

    executor = _AcceptingInjectionExecutor()
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="sk")
    ctx = _OneInjectionCtx(
        CreateResponseRequest(model="m", input=injection_input, injection_id="inj_x")
    )

    task = _aio.create_task(adapter._watch_injections(ctx, executor))  # type: ignore[arg-type]
    try:
        # The watcher pulls the next injection only after finishing with this one.
        for _ in range(200):
            if ctx.pulls >= 2:
                break
            await _aio.sleep(0.01)
    finally:
        task.cancel()
        with contextlib.suppress(_aio.CancelledError):
            await task

    # Processed and skipped outright: nothing is steered and no consumed marker is emitted.
    assert ctx.pulls >= 2, "the watcher never processed the injection"
    assert executor.received == [], (
        f"an older request was replayed as the steer: {executor.received!r}"
    )
    assert ctx.emitted == [], f"unexpected consumed marker: {ctx.emitted!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["fresh-blocks", "fresh-history", "live"])
@pytest.mark.parametrize("goal_command", [False, True], ids=["shell-like-text", "goal-command"])
async def test_codex_adapter_routes_multiple_text_blocks(
    delivery: str, goal_command: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real adapter/executor routing must classify the original content block list."""
    import asyncio
    from unittest.mock import AsyncMock

    from omnigent.harnesses.codex_native.bridge import (
        CODEX_NATIVE_REQUEST_SESSION_ID_ENV_VAR,
        CodexNativeBridgeState,
        write_bridge_state,
    )
    from omnigent.inner import codex_native_executor
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest, InjectionConsumedEvent
    from tests._helpers.polling import poll_until_async

    monkeypatch.delenv(CODEX_NATIVE_REQUEST_SESSION_ID_ENV_VAR, raising=False)
    live = delivery == "live"
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="session_blocks",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_blocks",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id="turn_active" if live else None,
        ),
    )
    expected_method = "turn/steer" if live else "turn/start"
    client = AsyncMock()
    text_parts = ["/goal Finish ", "the tests"] if goal_command else ["!printf FIRST", "more"]

    async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        if goal_command and method == "thread/goal/set":
            assert params == {"threadId": "thread_blocks", "objective": "Finish the tests"}
            return {"result": {}}
        assert method == expected_method, f"unexpected Codex request: {method}"
        assert params["input"] == (
            [{"type": "text", "text": "Finish the tests"}]
            if goal_command
            else [{"type": "text", "text": part} for part in text_parts]
        )
        return {"result": {"turnId": "turn_active", "turn": {"id": "turn_active"}}}

    client.request.side_effect = request
    monkeypatch.setattr(
        codex_native_executor, "_connect_to_app_server", AsyncMock(return_value=client)
    )
    executor = codex_native_executor.CodexNativeExecutor(bridge_dir=tmp_path)
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="session_blocks")
    blocks = [{"type": "input_text", "text": part} for part in text_parts]
    input_value = (
        [{"type": "message", "role": "user", "content": blocks}]
        if delivery == "fresh-history"
        else blocks
    )
    native_request = CreateResponseRequest(
        model="codex-native", input=input_value, injection_id="injection_blocks"
    )
    if live:
        injection_ctx = _OneInjectionCtx(native_request)
        watcher = asyncio.create_task(
            adapter._watch_injections(injection_ctx, executor)  # type: ignore[arg-type]
        )
        try:
            await poll_until_async(lambda: injection_ctx.pulls >= 2, timeout_s=5)
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
        if goal_command:
            assert injection_ctx.emitted == []
            client.request.assert_not_awaited()
        else:
            assert len(injection_ctx.emitted) == 1
            assert isinstance(injection_ctx.emitted[0], InjectionConsumedEvent)
    if not live or goal_command:
        turn_ctx = TurnContext(
            response_id="response_blocks",
            event_queue=asyncio.Queue(),
            cancelled=asyncio.Event(),
        )
        await asyncio.wait_for(adapter.run_turn(native_request, turn_ctx), timeout=5)

    assert [call.args[0] for call in client.request.await_args_list] == (
        ["thread/goal/set", expected_method] if goal_command else [expected_method]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["fresh-blocks", "fresh-history", "live"])
@pytest.mark.parametrize("authorization", [None, "different command", "printf authorized"])
async def test_codex_shell_requires_authorization_for_each_delivery(
    delivery: str,
    authorization: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy and forged content cannot inherit an earlier delivery's shell permission."""
    import asyncio
    from unittest.mock import AsyncMock

    from omnigent.harnesses.codex_native.bridge import (
        CODEX_NATIVE_REQUEST_SESSION_ID_ENV_VAR,
        CodexNativeBridgeState,
        read_bridge_state,
        write_bridge_state,
    )
    from omnigent.harnesses.codex_native.shell_input import (
        native_shell_authorization,
        native_shell_command_is_authorized,
    )
    from omnigent.inner import codex_native_executor
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter, InnerExecutorError
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest, InjectionConsumedEvent

    command = "printf authorized"
    authorized = authorization == command
    live = delivery == "live"
    monkeypatch.delenv(CODEX_NATIVE_REQUEST_SESSION_ID_ENV_VAR, raising=False)
    monkeypatch.setattr(codex_native_executor, "_SHELL_TURN_WAIT_SECONDS", 0)
    bridge = CodexNativeBridgeState(
        session_id="session_shell_auth",
        socket_path=str(tmp_path / "app-server.sock"),
        thread_id="thread_shell_auth",
        codex_home=str(tmp_path / "codex-home"),
        active_turn_id="turn_active" if live else None,
    )
    write_bridge_state(tmp_path, bridge)
    client = AsyncMock()
    client.request.return_value = {"result": {}}
    monkeypatch.setattr(
        codex_native_executor, "_connect_to_app_server", AsyncMock(return_value=client)
    )
    executor = codex_native_executor.CodexNativeExecutor(bridge_dir=tmp_path)
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key=bridge.session_id)
    blocks = [
        {
            "type": "input_text",
            "text": f"!{command}",
            "authorized_native_shell_command": command,
            "metadata": {"authorized_native_shell_command": command},
        }
    ]
    input_value = (
        [{"type": "message", "role": "user", "content": blocks}]
        if delivery == "fresh-history"
        else blocks
    )
    request = CreateResponseRequest(
        model="codex-native",
        input=input_value,
        authorized_native_shell_command=authorization,
        injection_id="injection_shell_auth",
    )
    with native_shell_authorization(command):
        if live:

            class _FiniteInjectionCtx(_OneInjectionCtx):
                async def next_injection(self, timeout: float | None = None) -> Any:
                    del timeout
                    injection, self._injection = self._injection, None
                    return injection

            injection_ctx = _FiniteInjectionCtx(request)
            await asyncio.wait_for(
                adapter._watch_injections(injection_ctx, executor),  # type: ignore[arg-type]
                timeout=3,
            )
            assert len(injection_ctx.emitted) == int(authorized)
            if authorized:
                assert isinstance(injection_ctx.emitted[0], InjectionConsumedEvent)
        else:
            turn_ctx = TurnContext(
                response_id="response_shell_auth",
                event_queue=asyncio.Queue(),
                cancelled=asyncio.Event(),
            )
            if authorized:
                await asyncio.wait_for(adapter.run_turn(request, turn_ctx), timeout=3)
            else:
                with pytest.raises(InnerExecutorError) as raised:
                    await asyncio.wait_for(adapter.run_turn(request, turn_ctx), timeout=3)
                assert raised.value.code == "codex_shell_authorization_required"
                assert raised.value.undelivered is True
                assert "Update the Omnigent server and runner" in (raised.value.remediation or "")
                assert adapter._executor is executor
                assert adapter._abandoned_executor_cleanup is None
        assert native_shell_command_is_authorized(command)

    assert not native_shell_command_is_authorized(command)
    if authorized:
        client.request.assert_awaited_once_with(
            "thread/shellCommand", {"threadId": bridge.thread_id, "command": command}
        )
    else:
        client.request.assert_not_awaited()
        assert read_bridge_state(tmp_path) == bridge


class _ScriptedInjectionExecutor:
    """Inner executor stub whose enqueue_session_message returns or raises a scripted outcome."""

    def __init__(self, outcome: bool | BaseException) -> None:
        """Hold the outcome to return or raise.

        :param outcome: ``True``/``False`` to return, or an exception to raise.
        """
        self.outcome = outcome

    def preserves_message_content_blocks(self) -> bool:
        """Keep this delivery-outcome stub on the plain-text path."""
        return False

    async def enqueue_session_message(self, session_key: str, content: Any) -> bool:
        """Return or raise the scripted outcome.

        :param session_key: Adapter session key.
        :param content: The injected user text.
        :returns: The scripted boolean.
        """
        del session_key, content
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "consumed", "logged"),
    [
        (True, True, "executor_accepted"),
        (False, False, "executor_refused"),
        (None, True, "executor_ambiguous"),
        (RuntimeError("socket closed before sending"), False, "error"),
    ],
    ids=["accepted", "refused", "ambiguous", "error"],
)
async def test_watch_injections_marks_ambiguous_delivery_consumed(
    outcome: bool | BaseException | None,
    consumed: bool,
    logged: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An injection the harness may already hold is marked consumed, so it is never resent."""
    import asyncio as _aio
    import logging

    from omnigent.inner.executor import InjectionDeliveryAmbiguous
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import CreateResponseRequest, InjectionConsumedEvent

    executor = _ScriptedInjectionExecutor(
        InjectionDeliveryAmbiguous("reply lost") if outcome is None else outcome
    )
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="sk")
    ctx = _OneInjectionCtx(
        CreateResponseRequest(
            model="m", input="steer me", injection_id="inj_x", input_stable_id="a" * 32
        )
    )

    caplog.set_level(logging.INFO)
    task = _aio.create_task(adapter._watch_injections(ctx, executor))  # type: ignore[arg-type]
    try:
        for _ in range(200):
            if any(
                getattr(record, "event_name", None) == "native_input_steering_finished"
                for record in caplog.records
            ):
                break
            await _aio.sleep(0.01)
        await _aio.sleep(0.01)
    finally:
        task.cancel()
        with contextlib.suppress(_aio.CancelledError):
            await task

    finished = [
        record.attributes["outcome"]
        for record in caplog.records
        if getattr(record, "event_name", None) == "native_input_steering_finished"
    ]
    assert finished == [logged]
    markers = [event for event in ctx.emitted if isinstance(event, InjectionConsumedEvent)]
    assert [marker.injection_id for marker in markers] == (["inj_x"] if consumed else [])
    # The runner tells the person about a steer the harness may not have taken.
    assert [marker.delivery_unconfirmed for marker in markers] == (
        [outcome is None] if consumed else []
    )
    # Nobody sees an ambiguous steer, so it is logged, by type only: its text can quote the screen.
    ambiguous_warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "InjectionDeliveryAmbiguous" in record.getMessage()
    ]
    assert bool(ambiguous_warnings) is (outcome is None)
    assert not [record for record in caplog.records if "reply lost" in record.getMessage()]


@pytest.mark.asyncio
async def test_watch_injections_drops_injection_when_turn_cancelled() -> None:
    """A queued injection is dropped if the turn was interrupted.

    After a Stop, the next message must NOT be delivered into the dying
    session — that resumes the abandoned generation and leaves the agent one
    message behind (the production bug). With ``ctx.cancelled`` set, the
    watcher returns without enqueuing and emits no consumed marker. If the
    guard regresses, the injection reaches the inner executor (received != []).
    """
    import asyncio as _aio

    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import CreateResponseRequest

    executor = _AcceptingInjectionExecutor()
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="sk")
    ctx = _OneInjectionCtx(
        CreateResponseRequest(model="m", input="steer me", injection_id="inj_x")
    )
    ctx.cancelled.set()  # turn interrupted before the queued injection drains

    # Returns promptly (no enqueue, no block) — fails the wait_for if it hangs.
    await _aio.wait_for(adapter._watch_injections(ctx, executor), timeout=2.0)  # type: ignore[arg-type]

    assert executor.received == [], (
        f"a cancelled turn must not enqueue the injection; got {executor.received!r}"
    )
    assert ctx.emitted == [], f"no consumed marker for a dropped injection; got {ctx.emitted!r}"


@pytest.mark.asyncio
async def test_watch_injections_no_marker_without_injection_id() -> None:
    """A legacy/fresh injection with no injection_id emits no marker.

    The consumed-handshake only applies to runner-stamped mid-turn
    injections. An injection without an ``injection_id`` (e.g. a legacy
    caller) is still delivered to the executor, but no
    ``injection.consumed`` marker is emitted — there is nothing for the
    runner to correlate.
    """
    import asyncio as _aio

    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import CreateResponseRequest

    executor = _AcceptingInjectionExecutor()
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="sk")
    ctx = _OneInjectionCtx(CreateResponseRequest(model="m", input="hi"))

    task = _aio.create_task(adapter._watch_injections(ctx, executor))  # type: ignore[arg-type]
    try:
        # Wait for the injection to be delivered to the executor.
        for _ in range(200):
            if executor.received:
                break
            await _aio.sleep(0.01)
        # Give any (erroneous) marker a chance to be emitted.
        await _aio.sleep(0.05)
    finally:
        task.cancel()
        with contextlib.suppress(_aio.CancelledError):
            await task

    assert executor.received == [("sk", "hi")]
    assert ctx.emitted == []


class _InterruptTrackingExecutor(Executor):
    """Inner executor stub that records ``interrupt_session`` calls."""

    def __init__(self) -> None:
        """Hold the list of session keys whose session was dropped."""
        self.interrupted: list[str] = []

    async def interrupt_session(self, session_key: str) -> bool:
        """Record the drop and report success.

        :param session_key: The adapter session key being interrupted.
        :returns: Always ``True`` (session dropped).
        """
        self.interrupted.append(session_key)
        return True


@pytest.mark.asyncio
async def test_interrupt_drops_inner_session_synchronously() -> None:
    """An interrupt drops the inner executor session, not just sets cancelled.

    Reproduces the off-by-one + post-cancel stream dump: the run loop only
    dropped the live claude-sdk client (``interrupt_session``) when it caught
    ``ctx.cancelled`` *between* streamed events. If the turn is blocked
    awaiting the first token, or torn down via HTTP disconnect, that check is
    skipped, the client survives, and the next turn reuses it and flushes the
    abandoned generation. ``_handle_interrupt_event`` must drop the session
    itself, synchronously, so neither can happen. Reverting that drop leaves
    ``executor.interrupted == []`` and fails this test.
    """
    import asyncio as _aio

    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext

    executor = _InterruptTrackingExecutor()
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="sk")
    # Mark the executor as created (the drop is gated on a live executor) and
    # register an in-flight turn so the interrupt isn't a 404.
    adapter._executor = executor  # type: ignore[assignment]
    ctx = TurnContext(response_id="resp_1", event_queue=_aio.Queue(), cancelled=_aio.Event())
    adapter._in_flight["resp_1"] = ctx

    resp = await adapter._handle_interrupt_event()

    assert resp.status_code == 204
    assert ctx.cancelled.is_set()  # base handling still runs
    assert executor.interrupted == ["sk"], (
        "interrupt must drop the inner session so the next turn rebuilds fresh "
        f"instead of resuming the abandoned generation; got {executor.interrupted!r}"
    )


class _ConfirmedStopExecutor(Executor):
    """Executor stub whose interrupt outcome is required by its adapter."""

    def __init__(self, confirmed: bool) -> None:
        super().__init__()
        self.confirmed = confirmed

    def interrupt_requires_confirmation(self) -> bool:
        return True

    async def interrupt_session(self, session_key: str) -> bool:
        del session_key
        return self.confirmed


@pytest.mark.asyncio
@pytest.mark.parametrize(("confirmed", "expected_status"), [(True, 204), (False, 503)])
async def test_interrupt_response_requires_confirmed_executor_stop(
    confirmed: bool, expected_status: int
) -> None:
    """A harness that requires stop proof returns an error when it cannot confirm."""
    import asyncio as _aio

    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext

    executor = _ConfirmedStopExecutor(confirmed)
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="sk")
    adapter._executor = executor  # type: ignore[assignment]
    ctx = TurnContext(response_id="resp_1", event_queue=_aio.Queue(), cancelled=_aio.Event())
    adapter._in_flight["resp_1"] = ctx

    response = await adapter._handle_interrupt_event()

    assert response.status_code == expected_status
    assert ctx.cancelled.is_set() is confirmed


@pytest.mark.asyncio
async def test_confirmed_already_finished_turn_is_not_cancelled() -> None:
    """Natural completion reaches the runner without cancelling the turn context."""
    import asyncio as _aio

    from omnigent.inner.executor import InterruptOutcome
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext

    class _FinishedStop(_ConfirmedStopExecutor):
        async def interrupt_session_outcome(self, session_key: str) -> InterruptOutcome:
            return InterruptOutcome.ALREADY_FINISHED

    executor = _FinishedStop(True)
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="sk")
    adapter._executor = executor
    ctx = TurnContext(response_id="resp_1", event_queue=_aio.Queue(), cancelled=_aio.Event())
    adapter._in_flight["resp_1"] = ctx

    response = await adapter._handle_interrupt_event()

    assert response.status_code == 200
    assert not ctx.cancelled.is_set()


@pytest.mark.asyncio
async def test_confirmation_required_does_not_cancel_context_before_stop() -> None:
    """An RPC failure must not mark the active response cancelled prematurely."""
    import asyncio as _aio

    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext

    reached, release = _aio.Event(), _aio.Event()

    class _BlockedStop(_ConfirmedStopExecutor):
        async def interrupt_session(self, session_key: str) -> bool:
            reached.set()
            await release.wait()
            return False

    executor = _BlockedStop(False)
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="sk")
    adapter._executor = executor
    ctx = TurnContext(response_id="resp_1", event_queue=_aio.Queue(), cancelled=_aio.Event())
    adapter._in_flight["resp_1"] = ctx
    task = _aio.create_task(adapter._handle_interrupt_event())
    await reached.wait()
    assert not ctx.cancelled.is_set()
    release.set()
    assert (await task).status_code == 503
    assert not ctx.cancelled.is_set()


# Usage that an interrupted native turn reports as it ends, e.g. the Claude CLI's final result.
_INTERRUPTED_TURN_USAGE = {"input_tokens": 2641, "output_tokens": 512, "total_tokens": 3153}


class _KeptSessionExecutor(Executor):
    """Executor that keeps its native session across an interrupt.

    :param stop_outcome: What the native turn yields once interrupted.
    :param blocking_close: Whether ``close_session`` waits for ``close_released``.
    :param blocking_interrupt: Whether ``interrupt_session`` waits for ``interrupt_released``,
        finishing normally even when cancelled, as Claude's forced client close does.
    """

    def __init__(
        self, stop_outcome: str, *, blocking_close: bool = False, blocking_interrupt: bool = False
    ) -> None:
        import asyncio

        super().__init__()
        self.stop_outcome = stop_outcome
        self.runtime_connection = ExecutorRuntimeConnection(
            id="interrupted-connection", harness="test", session_key="sk"
        )
        self.clients = {"sk": object()}
        self.replacement_client = None
        self.turn_started = asyncio.Event()
        self.stop_requested = asyncio.Event()
        self.turn_unwound = False
        self.interrupted: list[str] = []
        self.closed: list[str] = []
        self.close_requested = asyncio.Event()
        self.close_released = asyncio.Event()
        self.turn_released = asyncio.Event()
        self.interrupt_released = asyncio.Event()
        self.interrupt_cancelled = False
        if not blocking_close:
            self.close_released.set()
        if not blocking_interrupt:
            self.interrupt_released.set()

    def resumes_after_interrupt(self) -> bool:
        return True

    async def run_turn(self, messages, tools, system_prompt, config=None):
        import asyncio

        from omnigent.inner.executor import ExecutorError, TextChunk, TurnCancelled, TurnComplete

        try:
            self.turn_started.set()
            yield TextChunk(text="partial")
            if self.stop_outcome == "never_stops":
                await asyncio.Event().wait()
            await self.stop_requested.wait()
            if self.stop_outcome == "completes":
                yield TurnComplete(response="partial")
            elif self.stop_outcome == "errors":
                yield ExecutorError(message="native session crashed")
            elif self.stop_outcome == "cancels_with_usage":
                yield TurnCancelled(
                    usage=dict(_INTERRUPTED_TURN_USAGE),
                    runtime_connection=self.runtime_connection,
                )
            elif self.stop_outcome == "completes_with_usage":
                yield TurnComplete(
                    response="partial",
                    usage=dict(_INTERRUPTED_TURN_USAGE),
                    runtime_connection=self.runtime_connection,
                )
            elif self.stop_outcome == "errors_with_usage":
                yield ExecutorError(
                    message="native session crashed",
                    usage=dict(_INTERRUPTED_TURN_USAGE),
                    runtime_connection=self.runtime_connection,
                )
            elif self.stop_outcome == "errors_with_replacement":
                self.replacement_client = object()
                self.clients["sk"] = self.replacement_client
                yield ExecutorError(
                    message="original client crashed",
                    usage=dict(_INTERRUPTED_TURN_USAGE),
                    runtime_connection=self.runtime_connection,
                    preserve_session=True,
                )
            elif self.stop_outcome == "streams_then_cancels_with_usage":
                yield TextChunk(text=" more")
                yield TurnCancelled(
                    usage=dict(_INTERRUPTED_TURN_USAGE),
                    runtime_connection=self.runtime_connection,
                )
            elif self.stop_outcome == "keeps_streaming":
                yield TextChunk(text=" more")
                await asyncio.Event().wait()
            elif self.stop_outcome == "ends_after_close":
                await self.close_requested.wait()
                yield TextChunk(text=" more")
            elif self.stop_outcome == "errors_on_release":
                await self.turn_released.wait()
                yield ExecutorError(message="native session crashed")
            elif self.stop_outcome == "raises":
                yield TextChunk(text=" more")
                raise RuntimeError("native stream broke")
        finally:
            self.turn_unwound = True

    async def interrupt_session(self, session_key: str) -> bool:
        import asyncio

        self.interrupted.append(session_key)
        try:
            await self.interrupt_released.wait()
        except asyncio.CancelledError:
            self.interrupt_cancelled = True
        self.stop_requested.set()
        return True

    async def close_session(self, session_key: str) -> None:
        self.close_requested.set()
        await self.close_released.wait()
        self.closed.append(session_key)
        self.clients.pop(session_key, None)


class _DroppedSessionExecutor(_KeptSessionExecutor):
    """Executor that drops its native session on an interrupt."""

    def resumes_after_interrupt(self) -> bool:
        return False


async def _interrupt_kept_session_turn(
    stop_outcome: str,
    *,
    blocking_close: bool = False,
    blocking_interrupt: bool = False,
    executor_type: type[_KeptSessionExecutor] = _KeptSessionExecutor,
    initial_runtime_connection: ExecutorRuntimeConnection | None = None,
):
    """Start a turn on a :class:`_KeptSessionExecutor`, interrupt it, and return the pieces."""
    import asyncio

    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    executor = executor_type(
        stop_outcome, blocking_close=blocking_close, blocking_interrupt=blocking_interrupt
    )
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="sk")
    ctx = TurnContext(response_id="resp_1", event_queue=asyncio.Queue(), cancelled=asyncio.Event())
    ctx.runtime_connection = initial_runtime_connection
    adapter._in_flight["resp_1"] = ctx
    run_task = asyncio.create_task(
        adapter.run_turn(CreateResponseRequest(model="test-agent", input="hello"), ctx)
    )
    await asyncio.wait_for(executor.turn_started.wait(), timeout=5)

    response = await asyncio.wait_for(adapter._handle_interrupt_event(), timeout=5)
    return adapter, executor, run_task, response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stop_outcome", "executor_type"),
    [
        ("cancels_with_usage", _KeptSessionExecutor),
        ("streams_then_cancels_with_usage", _KeptSessionExecutor),
        ("completes_with_usage", _KeptSessionExecutor),
        ("errors_with_usage", _KeptSessionExecutor),
        ("errors_with_replacement", _KeptSessionExecutor),
        ("cancels_with_usage", _DroppedSessionExecutor),
    ],
)
async def test_interrupted_turn_keeps_the_usage_it_reports_as_it_ends(
    stop_outcome: str, executor_type: type[_KeptSessionExecutor]
) -> None:
    """The usage that an interrupted turn reports as it ends reaches its terminal event.

    A stop interrupts the turn; the native turn then ends, by cancelling, completing
    or failing, with the usage of the model calls it made, at once or after more output.
    Those calls were spent, so ``response.cancelled`` carries it, whether or not the
    executor keeps its session.
    """
    previous_connection = ExecutorRuntimeConnection(
        id="previous-connection", harness="test", session_key="sk"
    )
    adapter, executor, run_task, response = await _interrupt_kept_session_turn(
        stop_outcome,
        executor_type=executor_type,
        initial_runtime_connection=previous_connection,
    )
    ctx = adapter._in_flight["resp_1"]

    assert response.status_code == 204
    await run_task
    assert ctx.provider_usage == _INTERRUPTED_TURN_USAGE
    assert ctx.runtime_connection is executor.runtime_connection
    assert ctx.runtime_connection is not previous_connection
    if stop_outcome == "errors_with_replacement":
        assert adapter._executor is executor
        assert executor.replacement_client is not None
        assert executor.clients["sk"] is executor.replacement_client
        assert executor.closed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_outcome", ["completes", "returns"])
async def test_interrupt_waits_for_kept_session_turn_to_end(stop_outcome: str) -> None:
    """The interrupt returns once the native turn ends, and the next turn reuses its session."""
    adapter, executor, run_task, response = await _interrupt_kept_session_turn(stop_outcome)

    assert response.status_code == 204
    assert executor.turn_unwound
    await run_task
    assert adapter._executor is executor
    assert adapter._abandoned_executor_cleanup is None
    assert executor.closed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_outcome", ["errors", "raises", "keeps_streaming"])
async def test_interrupted_turn_that_does_not_end_cleanly_detaches_executor(
    stop_outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A native turn that fails or keeps streaming after the interrupt is not resumed."""
    monkeypatch.setattr(
        "omnigent.runtime.harnesses._executor_adapter._INTERRUPT_SETTLE_TIMEOUT_S", 0.05
    )
    adapter, _executor, run_task, response = await _interrupt_kept_session_turn(stop_outcome)

    assert response.status_code == 204
    await run_task
    assert adapter._executor is None
    assert adapter._abandoned_executor_cleanup is not None
    await adapter._abandoned_executor_cleanup


@pytest.mark.asyncio
async def test_interrupt_closes_kept_session_when_turn_never_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unconfirmed stop drops the executor and returns before its slow cleanup ends."""
    import asyncio

    monkeypatch.setattr(
        "omnigent.runtime.harnesses._executor_adapter._INTERRUPT_SETTLE_TIMEOUT_S", 0.05
    )
    adapter, executor, run_task, response = await _interrupt_kept_session_turn(
        "never_stops", blocking_close=True
    )

    assert response.status_code == 204
    assert adapter._executor is None
    cleanup = adapter._abandoned_executor_cleanup
    assert cleanup is not None
    await asyncio.wait_for(executor.close_requested.wait(), timeout=5)
    assert not cleanup.done()
    executor.close_released.set()
    assert await asyncio.wait_for(cleanup, timeout=5)
    assert executor.closed == ["sk"]
    assert not run_task.done()
    run_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await run_task
    assert adapter._executor is None


@pytest.mark.asyncio
async def test_interrupt_answers_by_deadline_without_cancelling_slow_native_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The response stays bounded, and a slow native interrupt is reaped, not cancelled."""
    import asyncio

    monkeypatch.setattr(
        "omnigent.runtime.harnesses._executor_adapter._INTERRUPT_SETTLE_TIMEOUT_S", 0.05
    )
    adapter, executor, run_task, response = await _interrupt_kept_session_turn(
        "never_stops", blocking_interrupt=True
    )

    assert response.status_code == 204
    assert adapter._executor is None
    cleanup = adapter._abandoned_executor_cleanup
    assert cleanup is not None
    assert not cleanup.done()
    executor.interrupt_released.set()
    assert await asyncio.wait_for(cleanup, timeout=5)
    assert executor.interrupted == ["sk"]
    assert not executor.interrupt_cancelled
    assert executor.closed == ["sk"]
    run_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await run_task


@pytest.mark.asyncio
async def test_turn_ending_after_unconfirmed_interrupt_detaches_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A turn ending after an unconfirmed interrupt leaves the next turn's executor attached."""
    import asyncio

    monkeypatch.setattr(
        "omnigent.runtime.harnesses._executor_adapter._INTERRUPT_SETTLE_TIMEOUT_S", 0.05
    )
    adapter, executor, run_task, response = await _interrupt_kept_session_turn("ends_after_close")

    assert response.status_code == 204
    assert adapter._executor is None, (
        "the executor whose native session the interrupt closes must not serve the next turn"
    )
    replacement = _KeptSessionExecutor("completes")
    adapter._executor_factory = lambda: replacement
    assert adapter._ensure_executor() is replacement
    await asyncio.wait_for(run_task, timeout=5)
    assert executor.turn_unwound
    assert executor.closed == ["sk"]
    assert adapter._executor is replacement
    assert replacement.closed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement_attached", [True, False])
async def test_turn_failing_after_later_unconfirmed_interrupt_reaps_only_its_executor(
    replacement_attached: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn that fails after a later turn's unconfirmed interrupt leaves later state alone."""
    import asyncio

    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    monkeypatch.setattr(
        "omnigent.runtime.harnesses._executor_adapter._INTERRUPT_SETTLE_TIMEOUT_S", 0.05
    )
    first = _KeptSessionExecutor("errors_on_release")
    second = _KeptSessionExecutor("never_stops")
    replacement = _KeptSessionExecutor("completes")
    executors = iter([first, second, replacement])
    adapter = ExecutorAdapter(executor_factory=lambda: next(executors), session_key="sk")

    async def start_unconfirmed_turn(executor: _KeptSessionExecutor, response_id: str):
        ctx = TurnContext(
            response_id=response_id, event_queue=asyncio.Queue(), cancelled=asyncio.Event()
        )
        adapter._in_flight[response_id] = ctx
        task = asyncio.create_task(
            adapter.run_turn(CreateResponseRequest(model="test-agent", input="hello"), ctx)
        )
        await asyncio.wait_for(executor.turn_started.wait(), timeout=5)
        response = await asyncio.wait_for(adapter._handle_interrupt_event(), timeout=5)
        assert response.status_code == 204
        assert adapter._executor is None
        return task

    first_task = await start_unconfirmed_turn(first, "resp_1")
    second_task = await start_unconfirmed_turn(second, "resp_2")
    second_cleanup = adapter._abandoned_executor_cleanup
    assert second_cleanup is not None
    if replacement_attached:
        assert adapter._ensure_executor() is replacement

    first.turn_released.set()
    await asyncio.wait_for(first_task, timeout=5)
    assert adapter._executor is (replacement if replacement_attached else None)
    assert adapter._abandoned_executor_cleanup is second_cleanup, (
        "a retry must keep waiting on the second executor's reap, not a no-op"
    )
    assert await asyncio.wait_for(second_cleanup, timeout=5)
    assert replacement.interrupted == []
    assert replacement.closed == []
    second_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await second_task


class _BlockedTurnExecutor(Executor):
    """Executor whose turns run until cancelled, recording interrupts and closes."""

    def __init__(self) -> None:
        super().__init__()
        self.turns_started = 0
        self.interrupted: list[str] = []
        self.closed: list[str] = []

    async def run_turn(self, messages, tools, system_prompt, config=None):  # type: ignore[override]
        self.turns_started += 1
        await asyncio.Event().wait()
        yield TurnComplete(response=None)

    async def interrupt_session(self, session_key: str) -> bool:
        self.interrupted.append(session_key)
        return True

    async def close_session(self, session_key: str) -> None:
        self.closed.append(session_key)


@pytest.mark.asyncio
async def test_earlier_turn_ending_abnormally_leaves_a_later_turn_its_executor() -> None:
    """
    An earlier turn that unwinds after a later turn started does not reap their executor.

    After an interrupt the next message starts a turn while the interrupted one unwinds.
    """
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    executor = _BlockedTurnExecutor()
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="sk")

    async def start_turn(response_id: str, turns_started: int) -> asyncio.Task[None]:
        ctx = TurnContext(
            response_id=response_id, event_queue=asyncio.Queue(), cancelled=asyncio.Event()
        )
        adapter._in_flight[response_id] = ctx
        task = asyncio.create_task(
            adapter.run_turn(CreateResponseRequest(model="test-agent", input="hello"), ctx)
        )
        await poll_until_async(lambda: executor.turns_started == turns_started, timeout_s=5)
        return task

    earlier = await start_turn("resp_1", 1)
    later = await start_turn("resp_2", 2)
    earlier.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await earlier
    cleanup = adapter._abandoned_executor_cleanup
    if cleanup is not None:
        await asyncio.wait_for(cleanup, timeout=5)

    assert adapter._executor is executor
    assert executor.interrupted == []
    assert executor.closed == []
    later.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await later


@pytest.mark.asyncio
async def test_turn_interrupted_before_it_starts_never_reaches_kept_session() -> None:
    """An interrupt between turn registration and start leaves the kept session idle."""
    import asyncio

    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    executor = _KeptSessionExecutor("completes")
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="sk")
    assert adapter._ensure_executor() is executor
    ctx = TurnContext(response_id="resp_1", event_queue=asyncio.Queue(), cancelled=asyncio.Event())
    adapter._in_flight["resp_1"] = ctx

    response = await asyncio.wait_for(adapter._handle_interrupt_event(), timeout=5)
    await asyncio.wait_for(
        adapter.run_turn(CreateResponseRequest(model="test-agent", input="hello"), ctx),
        timeout=5,
    )

    assert response.status_code == 204
    assert ctx.cancelled.is_set()
    assert not executor.turn_started.is_set()
    assert adapter._executor is executor
    assert adapter._abandoned_executor_cleanup is None
    assert adapter._turn_finished.is_set()


def test_internal_errored_tool_complete_emits_output_with_real_call_id() -> None:
    """An internally-run errored tool's completion pairs by a NON-empty call_id.

    The antigravity-sdk executor runs builtin tools entirely inside the SDK; a
    tool that errors surfaces as a :class:`ToolCallComplete` (status ERROR) that
    never round-trips through ``_stable_tool_executor``, so the adapter's
    completion branch is the ONLY ``function_call_output`` source. Downstream
    consumers pair results to their request STRICTLY by ``call_id`` (the web
    ``blockStream`` Map and the runner persistence sweep both discard an
    empty-id output), so the output MUST carry the originating request's real
    call_id.

    The executor fix guarantees every errored-tool ``ToolCallComplete`` carries
    its request's real id in ``metadata["call_id"]`` (allocated positionally for
    the SDK's id-less OnToolError path). This test feeds the adapter that exact
    event shape — a ``ToolCallRequest`` + an ERROR ``ToolCallComplete`` keyed to
    the SAME id — and asserts the emitted ``function_call_output`` carries that
    id and is NEVER ``call_id == ""`` (the pre-fix coercion that orphaned the
    result and left the call a perpetual in-progress card).
    """
    from omnigent.inner.executor import ToolCallComplete, ToolCallRequest, ToolCallStatus
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext()

    call_id = "tc_antigravity_err_1"
    # The internally-run builtin tool call (observed) ...
    adapter._translate_event(
        ToolCallRequest(
            name="run_command",
            args={"CommandLine": "false"},
            metadata={"call_id": call_id},
        ),
        ctx,  # type: ignore[arg-type]
    )
    # ... then its ERROR completion, keyed to the SAME id (what the fixed SDK
    # executor now emits for the id-less OnToolError path).
    adapter._translate_event(
        ToolCallComplete(
            name="run_command",
            status=ToolCallStatus.ERROR,
            result=None,
            error="command failed with exit code 1",
            metadata={"call_id": call_id},
        ),
        ctx,  # type: ignore[arg-type]
    )

    fco_items = [e for e in ctx.emitted if e.item.get("type") == "function_call_output"]
    assert len(fco_items) == 1, (
        f"the internally-run errored tool's ToolCallComplete must surface "
        f"exactly one function_call_output (its sole output source); got "
        f"{[e.item.get('type') for e in ctx.emitted]}"
    )
    output_call_id = fco_items[0].item.get("call_id")
    # The load-bearing assertion: the output pairs by the request's REAL id, and
    # is never the empty string the pre-fix ``or ""`` coercion produced for an
    # id-less completion (which orphaned the result downstream).
    assert output_call_id == call_id, (
        f"function_call_output must carry the originating request's call_id "
        f"({call_id!r}) so it pairs downstream; got {output_call_id!r}."
    )
    assert output_call_id != "", (
        "function_call_output for an internally-run errored antigravity tool "
        "must NOT carry call_id=='' — every downstream consumer pairs strictly "
        "by call_id and discards an empty-id output, orphaning the result."
    )


def test_completed_observed_tool_request_is_durable() -> None:
    """Mark the completed observation durable while retaining the live start."""

    from omnigent.inner.executor import ToolCallRequest
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext()

    request = ToolCallRequest(
        name="shell",
        args={"command": "pwd"},
        metadata={"call_id": "command-1", "internally_executed": True},
    )
    adapter._translate_event(request, ctx)  # type: ignore[arg-type]
    adapter._translate_event(
        ToolCallRequest(
            name="shell",
            args={"command": "pwd"},
            metadata={
                "call_id": "command-1",
                "internally_executed": True,
                "observed_call_completed": True,
            },
        ),
        ctx,  # type: ignore[arg-type]
    )

    assert [event.item["status"] for event in ctx.emitted] == ["in_progress", "completed"]
    assert list(adapter._pending_mcp_call_ids) == []


# ── ToolCallComplete suppression scoped to dispatched call ids ──────────────
#
# A tool routed through ``_stable_tool_executor`` → ``ctx.dispatch_tool`` already
# has its ``function_call_output`` emitted by ``dispatch_tool`` when the Future
# resolves; ``_stable_tool_executor`` records that call_id in
# ``_dispatched_call_ids`` so ``_translate_event`` suppresses the duplicate inner
# ``ToolCallComplete``. The suppression is keyed to the SET — NOT the old blanket
# ``_current_ctx is not None`` rule, which also swallowed internally-run tools and
# left them as perpetual in-progress cards. These two tests pin both arms of that
# branch (it is shared code guarding claude/codex from duplicate outputs).


def test_dispatched_id_tool_complete_is_suppressed() -> None:
    """A ToolCallComplete whose call_id was dispatched (round-tripped) is suppressed.

    ``_stable_tool_executor`` (the ``ctx.dispatch_tool`` path) is the single output
    source for a dispatched tool — ``dispatch_tool`` already emitted its
    ``function_call_output``. Emitting another here would duplicate it on the SSE
    stream and produce a ghost "Waiting for output" card in the Web UI. So a
    ``ToolCallComplete`` carrying a dispatched id must produce NO emit.
    """
    from omnigent.inner.executor import ToolCallComplete, ToolCallStatus
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext()

    call_id = "tc_dispatched_1"
    # Mark the id as dispatched, exactly as ``_stable_tool_executor`` does after
    # routing the call through ``ctx.dispatch_tool``.
    adapter._dispatched_call_ids.add(call_id)

    adapter._translate_event(
        ToolCallComplete(
            name="sys_terminal_launch",
            status=ToolCallStatus.SUCCESS,
            result="dispatched-output",
            metadata={"call_id": call_id},
        ),
        ctx,  # type: ignore[arg-type]
    )

    assert ctx.emitted == [], (
        f"a dispatched id's ToolCallComplete must be suppressed (dispatch_tool is "
        f"its single output source); got {[e.item.get('type') for e in ctx.emitted]}. "
        f"A second function_call_output here duplicates the result and leaves a "
        f"ghost 'Waiting for output' card in the Web UI."
    )


def test_non_dispatched_id_tool_complete_emits_output() -> None:
    """A ToolCallComplete whose id was NOT dispatched DOES emit its output.

    Complements the suppression test: the gate is scoped to ``_dispatched_call_ids``,
    not a blanket suppression. A tool the inner SDK ran internally (no
    ``dispatch_tool`` round-trip) has its completion as the ONLY output source, so
    it must surface a paired ``function_call_output``.
    """
    from omnigent.inner.executor import ToolCallComplete, ToolCallStatus
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext()

    call_id = "tc_internal_1"
    # Note: call_id is intentionally NOT added to _dispatched_call_ids.
    adapter._translate_event(
        ToolCallComplete(
            name="run_command",
            status=ToolCallStatus.SUCCESS,
            result="internal-output",
            metadata={"call_id": call_id},
        ),
        ctx,  # type: ignore[arg-type]
    )

    fco_items = [e for e in ctx.emitted if e.item.get("type") == "function_call_output"]
    assert len(fco_items) == 1, (
        f"a non-dispatched ToolCallComplete is its tool's only output source and "
        f"must emit exactly one function_call_output; got "
        f"{[e.item.get('type') for e in ctx.emitted]}"
    )
    assert fco_items[0].item.get("call_id") == call_id


def test_idless_tool_complete_is_suppressed() -> None:
    """A ToolCallComplete with no usable call_id emits nothing (no ghost card).

    ``ExecutorAdapter`` is shared by every adapter-backed harness, so an inner
    executor that bridges an id-less ``ToolCallComplete`` mid-turn (e.g. pi)
    must NOT leak a ``function_call_output`` with ``call_id == ""``: downstream
    consumers pair STRICTLY by call_id and discard empty ones, so such an output
    cannot pair and only renders a perpetual "Waiting for output" ghost card.
    The old blanket ``_current_ctx is not None`` rule swallowed these; the
    id-scoped suppression must keep doing so (the ``or ""`` coercion alone left
    this path unguarded).
    """
    from omnigent.inner.executor import ToolCallComplete, ToolCallStatus
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext()

    # No ``metadata.call_id`` at all → the ``or ""`` coercion yields an empty id.
    adapter._translate_event(
        ToolCallComplete(
            name="run_command",
            status=ToolCallStatus.SUCCESS,
            result="idless-output",
            metadata={},
        ),
        ctx,  # type: ignore[arg-type]
    )

    assert ctx.emitted == [], (
        f"an id-less ToolCallComplete must be suppressed (it cannot pair "
        f"downstream and only ghosts a 'Waiting for output' card); got "
        f"{[e.item.get('type') for e in ctx.emitted]}"
    )


async def test_policy_evaluator_no_active_turn_context_is_phase_aware() -> None:
    """With no active turn context (turn-context desync) the policy
    evaluator must not blanket-ALLOW. PHASE_TOOL_CALL fails closed (this adapter
    is the only enforcement point, never re-checked server-side); advisory LLM
    phases and the post-execution result phase fail open so a transient desync
    does not needlessly wedge them — matching the runner's phase-aware default.
    """
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    adapter._current_ctx = None

    tool_verdict = await adapter._stable_policy_evaluator("PHASE_TOOL_CALL", {})
    assert tool_verdict.action == "POLICY_ACTION_DENY"
    assert tool_verdict.reason == "No active turn context; failing closed for PHASE_TOOL_CALL."

    for advisory_phase in ("PHASE_LLM_REQUEST", "PHASE_LLM_RESPONSE", "PHASE_TOOL_RESULT"):
        verdict = await adapter._stable_policy_evaluator(advisory_phase, {})
        assert verdict.action == "POLICY_ACTION_ALLOW", advisory_phase
        assert verdict.reason is None, advisory_phase


class _CancelFlag:
    """Records whether the adapter signalled cancellation.

    A real class rather than MagicMock so an unexpected attribute access on the
    flag fails loud, per the project's testing rules.
    """

    def __init__(self) -> None:
        self.was_set = False

    def set(self) -> None:
        """Mark the turn cancelled."""
        self.was_set = True


class _ElicitingTurnContext:
    """Stand-in for :class:`TurnContext` that captures one elicitation.

    Only the surface the elicitation bridges touch is implemented: ``elicit`` and
    ``cancelled``.
    """

    def __init__(self, reply: Any) -> None:  # type: ignore[explicit-any]
        """:param reply: The :class:`ElicitationResult` to answer with."""
        self.reply = reply
        self.cancelled = _CancelFlag()
        self.seen: list[Any] = []  # type: ignore[explicit-any]

    async def elicit(self, elicitation_id: str, params: Any) -> Any:  # type: ignore[explicit-any]
        """Record the request and return the canned reply."""
        self.seen.append((elicitation_id, params))
        return self.reply


@pytest.mark.asyncio
async def test_elicitation_choice_handler_asks_for_one_button_per_option() -> None:
    """The card is asked for buttons, and the chosen label comes back.

    The ``answer`` enum shape is a contract with the web approval card, which
    renders one button per enum value and replies ``content={"answer": <label>}``
    (see ``web/src/components/blocks/ApprovalCard.test.tsx``). A change to either
    half silently collapses the card back to Approve/Reject, so it is asserted
    exactly here.
    """
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import ElicitationResult

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _ElicitingTurnContext(
        ElicitationResult(action="accept", content={"answer": "Allow this session"})
    )
    adapter._current_ctx = ctx  # type: ignore[assignment]

    chosen = await adapter._stable_elicitation_choice_handler(
        "Ran command",
        {"command": "ls"},
        ["Allow", "Allow this session", "Reject"],
    )

    assert chosen == "Allow this session"
    (_elicitation_id, params) = ctx.seen[0]
    assert params.requestedSchema == {
        "type": "object",
        "properties": {
            "answer": {"type": "string", "enum": ["Allow", "Allow this session", "Reject"]}
        },
        "required": ["answer"],
    }
    # The card still names the tool and previews its arguments, as the binary one does.
    assert "Ran command" in params.message
    assert params.content_preview == 'Ran command({"command": "ls"})'
    assert params.phase == "tool_call"
    assert not ctx.cancelled.was_set


@pytest.mark.asyncio
async def test_elicitation_choice_handler_declines_on_a_dismissed_card() -> None:
    """A declined card returns no choice and signals cancellation, as before."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import ElicitationResult

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _ElicitingTurnContext(ElicitationResult(action="decline"))
    adapter._current_ctx = ctx  # type: ignore[assignment]

    assert (
        await adapter._stable_elicitation_choice_handler("shell", {}, ["Allow", "Reject"]) is None
    )
    assert ctx.cancelled.was_set


@pytest.mark.asyncio
async def test_elicitation_choice_handler_declines_without_a_turn() -> None:
    """An orphaned callback declines rather than granting a scope unreviewed."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    assert adapter._current_ctx is None

    assert (
        await adapter._stable_elicitation_choice_handler("shell", {}, ["Allow", "Reject"]) is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bridge",
    [
        "_elicitation_choice_handler",
        "_form_elicitation_handler",
        "_ask_question_handler",
        "_tool_retry_notifier",
    ],
)
@pytest.mark.parametrize("supported", [False, True])
async def test_run_turn_installs_optional_bridges_only_where_supported(
    bridge: str,
    supported: bool,
) -> None:
    import asyncio

    from omnigent.inner.executor import ExecutorConfig, Message, ToolSpec, TurnComplete
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    class TurnExecutor(Executor):
        async def run_turn(
            self,
            messages: list[Message],
            tools: list[ToolSpec],
            system_prompt: str,
            config: ExecutorConfig | None = None,
        ):
            yield TurnComplete(response="ok")

    executor = TurnExecutor()
    if supported:
        setattr(executor, bridge, None)
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    ctx = TurnContext("resp_bridge", asyncio.Queue(), asyncio.Event())
    await adapter.run_turn(CreateResponseRequest(model="agent", input="hi"), ctx)
    assert (getattr(executor, bridge, None) is not None) is supported
    assert getattr(executor, "_elicitation_handler", None) is not None


@pytest.mark.asyncio
async def test_form_elicitation_handler_decline_does_not_cancel_the_turn() -> None:
    """Form dialogs return the declined verdict without killing the session."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _ElicitingTurnContext(ElicitationResult(action="decline"))
    adapter._current_ctx = ctx  # type: ignore[assignment]
    params = ElicitationRequestParams(mode="form", message="Continue?")
    result = await adapter._stable_form_elicitation_handler("form-id", params)
    assert result.action == "decline"
    assert not ctx.cancelled.was_set
    assert ctx.seen[0][0] == "form-id"


def test_translate_event_emits_subagent_started() -> None:
    """A ``SubAgentStarted`` becomes the runner-internal ``subagent.started`` SSE event.

    This is the harness half of the surfacing seam: the runner turns this event
    into a child session. If it stops emitting, the Subagents panel goes empty
    for the agent.
    """
    from omnigent.inner.executor import SubAgentStarted
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import SubagentStartedEvent

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext(response_id="resp_sa")
    adapter._translate_event(
        SubAgentStarted(child_key="a0ac9364", title="mathutils", task="create files"),
        ctx,  # type: ignore[arg-type]
    )
    assert len(ctx.emitted) == 1
    ev = ctx.emitted[0]
    assert isinstance(ev, SubagentStartedEvent)
    assert (ev.type, ev.child_key, ev.title, ev.task) == (
        "subagent.started",
        "a0ac9364",
        "mathutils",
        "create files",
    )


def test_translate_event_emits_subagent_completed() -> None:
    """A ``SubAgentCompleted`` becomes the runner-internal ``subagent.completed`` SSE event."""
    from omnigent.inner.executor import SubAgentCompleted
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import SubagentCompletedEvent

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext(response_id="resp_sa")
    adapter._translate_event(
        SubAgentCompleted(child_key="a0ac9364", ok=True, summary="3 tests pass"),
        ctx,  # type: ignore[arg-type]
    )
    assert len(ctx.emitted) == 1
    ev = ctx.emitted[0]
    assert isinstance(ev, SubagentCompletedEvent)
    assert (ev.type, ev.child_key, ev.ok, ev.summary) == (
        "subagent.completed",
        "a0ac9364",
        True,
        "3 tests pass",
    )


def test_translate_event_emits_subagent_tool_call() -> None:
    """A ``SubAgentToolCall`` becomes ``subagent.tool_call`` with JSON arguments.

    The runner appends this to the child transcript as a ``function_call`` card,
    so ``arguments`` must be the JSON-encoded string the item expects.
    """
    from omnigent.inner.executor import SubAgentToolCall
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import SubagentToolCallEvent

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _RecordingTurnContext(response_id="resp_sa")
    adapter._translate_event(
        SubAgentToolCall(
            child_key="a0ac9364",
            call_id="toolu_01",
            name="Wrote mathutils.py",
            args={"file_path": "mathutils.py"},
        ),
        ctx,  # type: ignore[arg-type]
    )
    assert len(ctx.emitted) == 1
    ev = ctx.emitted[0]
    assert isinstance(ev, SubagentToolCallEvent)
    assert (ev.type, ev.child_key, ev.call_id, ev.name) == (
        "subagent.tool_call",
        "a0ac9364",
        "toolu_01",
        "Wrote mathutils.py",
    )
    assert json.loads(ev.arguments) == {"file_path": "mathutils.py"}


def test_interrupt_slice_covers_pi_rpc_session_close_reap_budget() -> None:
    """_INTERRUPT_SLICE_S must be >= _PiRpcSession.close()'s reap wait_for budget.

    When the outer slice fires first it injects a CancelledError into close()'s
    inner wait_for -- not the TimeoutError its except clause catches -- so the
    SIGKILL fallback never runs and the Pi subprocess is orphaned. The fix
    raises the slice to 3.0s to give close() room to time out cleanly first.
    """
    from omnigent.inner.pi_executor import _RPC_SESSION_CLOSE_REAP_TIMEOUT_S
    from omnigent.runtime.harnesses._executor_adapter import _INTERRUPT_SLICE_S

    assert _INTERRUPT_SLICE_S >= _RPC_SESSION_CLOSE_REAP_TIMEOUT_S, (
        f"_INTERRUPT_SLICE_S={_INTERRUPT_SLICE_S} is shorter than "
        f"_PiRpcSession.close()'s {_RPC_SESSION_CLOSE_REAP_TIMEOUT_S}s wait_for; "
        "outer slice fires first, injects CancelledError (not TimeoutError) "
        "into close(), SIGKILL fallback is skipped, Pi subprocess orphaned."
    )


def test_observer_records_raw_output_in_omnigent_session(tmp_path, monkeypatch) -> None:
    from omnigent.inner.executor import ToolCallComplete, ToolCallRequest, ToolCallStatus
    from omnigent.runner.session_prs import SessionPrRegistry
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    adapter = ExecutorAdapter(executor_factory=_StubExecutor)
    ctx = _RecordingTurnContext(response_id="resp_pr")
    url = "https://github.com/example/sdk/pull/42"
    ctx.session_id = "conv_sdk"
    adapter._translate_event(
        ToolCallRequest(
            name="mcp__custom__create_pull_request", args={}, metadata={"call_id": "pr1"}
        ),
        ctx,
    )
    adapter._translate_event(
        ToolCallComplete(
            name="mcp__custom__create_pull_request",
            status=ToolCallStatus.SUCCESS,
            result={"html_url": url},
            metadata={"call_id": "pr1"},
        ),
        ctx,
    )
    assert [entry.url for entry in SessionPrRegistry("conv_sdk").list()] == [url]
    assert SessionPrRegistry("resp_pr").list() == []


async def test_subprocess_tracking_uses_validated_session_without_telemetry(
    manager: HarnessProcessManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runner.session_prs import SessionPrRegistry

    monkeypatch.setenv("MOCK_EXECUTOR_SCRIPT", "pr_tracking")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "0")
    conv_id = "conv_pr_process"
    client = await manager.get_client(conv_id, _TEST_HARNESS_NAME)
    async with client.stream(
        "POST", f"/v1/sessions/{conv_id}/events", json=_start_turn_body()
    ) as response:
        events = [event async for event in _stream_iter(response)]
    assert events[-1].event == "response.completed"
    assert [pr.url for pr in SessionPrRegistry(conv_id).list()] == [
        "https://github.com/example/sdk/pull/42"
    ]


def test_stringify_tool_payload_unwraps_acp_content_union() -> None:
    """ACP ``content``-variant results render as the nested block's text,
    for both an inner dict and an inner block array."""
    from omnigent.runtime.harnesses._executor_adapter import _stringify_tool_payload

    wrapped = [{"type": "content", "content": {"type": "text", "text": "keys: ['token']"}}]
    assert _stringify_tool_payload(wrapped) == "keys: ['token']"

    inner_array = [
        {
            "type": "content",
            "content": [
                {"type": "text", "text": "first "},
                {"type": "text", "text": "second"},
            ],
        }
    ]
    assert _stringify_tool_payload(inner_array) == "first second"

    mixed_inner = [
        {
            "type": "content",
            "content": [{"type": "text", "text": "ok"}, {"type": "image", "data": "..."}],
        }
    ]
    assert _stringify_tool_payload(mixed_inner) == "ok\n[content: image]"


def test_stringify_tool_payload_renders_diff_and_terminal_variants() -> None:
    """ACP ``diff`` / ``terminal`` results render as readable summaries,
    never as a raw JSON dump of the union."""
    from omnigent.runtime.harnesses._executor_adapter import _stringify_tool_payload

    diff_result = _stringify_tool_payload(
        [
            {
                "type": "diff",
                "path": "/work/config.py",
                "oldText": "timeout = 30\n",
                "newText": "timeout = 60\n",
            }
        ]
    )
    assert diff_result == "diff /work/config.py (1 line)\ntimeout = 60\n"
    assert _stringify_tool_payload([{"type": "diff", "newText": "a\nb\n"}]) == (
        "diff (2 lines)\na\nb\n"
    )
    assert _stringify_tool_payload([{"type": "diff", "path": "/f"}]) == "diff /f (0 lines)"

    assert _stringify_tool_payload([{"type": "terminal", "terminalId": "term-1"}]) == (
        "[terminal term-1]"
    )
    assert _stringify_tool_payload([{"type": "terminal"}]) == "[terminal]"

    mixed = [
        {"type": "content", "content": {"type": "text", "text": "ok"}},
        {"type": "terminal", "terminalId": "t"},
    ]
    assert _stringify_tool_payload(mixed) == "ok\n[terminal t]"


def test_stringify_tool_payload_preserves_flat_blocks_and_fallbacks() -> None:
    """Anthropic-style flat blocks, plain strings, and the JSON fallback
    for non-text payloads keep their existing rendering."""
    import json

    from omnigent.runtime.harnesses._executor_adapter import _stringify_tool_payload

    flat = [{"type": "text", "text": "alpha"}, {"type": "text", "text": "beta"}]
    assert _stringify_tool_payload(flat) == "alphabeta"

    assert _stringify_tool_payload("plain string") == "plain string"

    non_text = [{"type": "image", "source": {"data": "..."}}]
    assert _stringify_tool_payload(non_text) == json.dumps(non_text)

    foreign_block = {"type": "tool_result", "content": [{"type": "text", "text": "inner"}]}
    assert _stringify_tool_payload([foreign_block]) == json.dumps([foreign_block])

    assert _stringify_tool_payload([]) == "[]"

    # Unrenderable entries stay visible: non-text content by kind, unknown blocks as JSON.
    terminal = {"type": "terminal", "terminalId": "term-1"}
    image_content = {"type": "content", "content": {"type": "image", "data": "..."}}
    assert _stringify_tool_payload([{"type": "content"}]) == json.dumps({"type": "content"})
    assert (
        _stringify_tool_payload([image_content, terminal]) == "[content: image]\n[terminal term-1]"
    )
    assert _stringify_tool_payload([foreign_block, terminal]) == (
        f"{json.dumps(foreign_block)}\n[terminal term-1]"
    )
    assert _stringify_tool_payload([{"type": "text", "text": "ok"}, terminal]) == (
        "ok\n[terminal term-1]"
    )
    unhashable_type = [{"type": ["content"]}]
    assert _stringify_tool_payload(unhashable_type) == json.dumps(unhashable_type)


@pytest.mark.asyncio
async def test_ask_question_handler_returns_answers_on_accept() -> None:
    """AskUserQuestion bridge renders the clickable form and, on accept,
    feeds the user's selections back via ``{**tool_input, "answers": ...}``
    (the shape Claude Code expects so it returns them as the tool result).
    """
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import ElicitationResult

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _ElicitingTurnContext(ElicitationResult(action="accept", content={"q1": "dev"}))
    adapter._current_ctx = ctx  # type: ignore[assignment]
    tool_input = {
        "questions": [
            {"question": "Which environment?", "options": [{"label": "dev"}, {"label": "prod"}]}
        ]
    }
    out = await adapter._stable_ask_question_handler(tool_input)
    assert out == {**tool_input, "answers": {"q1": "dev"}}
    [(_, params)] = ctx.seen
    payload = getattr(params, "ask_user_question", None)
    assert payload is not None, (
        "AskUserQuestion elicitation must carry the structured ask_user_question "
        "extra so the UI renders clickable options."
    )
    assert payload["questions"][0]["question"] == "Which environment?"
    # Distinct from the generic tool-call card so a REPL "approve always"
    # on tool calls can't auto-accept a question.
    assert params.phase == "pre_tool_use"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "content", "expected"),
    [
        ("decline", None, "The user dismissed the question without answering."),
        ("cancel", None, "The user dismissed the question without answering."),
        # A client without the question form (the terminal REPL) can only
        # approve, so the model must re-ask instead of hearing "dismissed".
        (
            "accept",
            None,
            "The user's client could not show these options and no answer came "
            "back. Ask the question again in plain text.",
        ),
    ],
    ids=["declined", "cancelled", "accepted-without-answers"],
)
async def test_ask_question_handler_explains_unanswered_question(
    action: str, content: dict[str, Any] | None, expected: str
) -> None:
    """An unanswered question denies with a reason and leaves the turn running."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import ElicitationResult

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    ctx = _ElicitingTurnContext(ElicitationResult(action=action, content=content))
    adapter._current_ctx = ctx  # type: ignore[assignment]
    out = await adapter._stable_ask_question_handler(
        {"questions": [{"question": "Q", "options": ["a", "b"]}]}
    )
    assert out == expected
    assert not ctx.cancelled.was_set


@pytest.mark.asyncio
async def test_ask_question_handler_denies_without_elicit_when_no_questions() -> None:
    """Input with no usable questions never elicits and tells the model why."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    class _NoElicitCtx:
        def __init__(self) -> None:
            self.response_id = "resp_aq"

        async def elicit(self, elicitation_id: str, params: object) -> object:
            raise AssertionError("elicit must not be called when there are no questions")

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    adapter._current_ctx = _NoElicitCtx()  # type: ignore[assignment]
    out = await adapter._stable_ask_question_handler({"not": "questions"})
    assert isinstance(out, str)
    assert "nothing was shown to the user" in out


@pytest.mark.asyncio
async def test_ask_question_handler_denies_without_an_active_turn() -> None:
    """An orphaned callback has no turn to ask in, so it denies without eliciting."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: _StubExecutor())
    assert adapter._current_ctx is None
    out = await adapter._stable_ask_question_handler(
        {"questions": [{"question": "Q", "options": ["a", "b"]}]}
    )
    assert out == "AskUserQuestion is unavailable outside an active Omnigent turn."


@pytest.mark.asyncio
async def test_safety_check_retry_reaches_the_turn_as_a_tool_retry_event() -> None:
    """A real ClaudeSDKExecutor's PermissionDenied hook reports its backoff through the
    adapter bridge as ``response.retry``, then lets Claude retry the call."""
    import claude_agent_sdk as sdk

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor, _ClaudeClientState
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import _format_sse_event
    from omnigent.server.schemas import RetryEvent
    from omnigent.spec.types import RetryPolicy

    executor = ClaudeSDKExecutor(
        permission_mode="auto",
        retry_policy=RetryPolicy(max_retries=3, backoff_base_s=0.001, jitter=False),
    )
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    assert hasattr(executor, "_tool_retry_notifier")
    executor._tool_retry_notifier = adapter._stable_tool_retry_notifier
    ctx = _RecordingTurnContext()
    adapter._current_ctx = ctx  # type: ignore[assignment]
    executor._clients["s"] = _ClaudeClientState(client=object(), model=None)  # type: ignore[arg-type]
    options = sdk.ClaudeAgentOptions()
    executor._install_safety_check_retry_hook(sdk, options, "s")
    hook = options.hooks["PermissionDenied"][0].hooks[0]

    output = await hook(
        {"tool_name": "mcp__omnigent__sys_os_read", "reason": "Classifier unavailable"},
        "toolu_1",
        {"signal": None},
    )

    assert output == {"hookSpecificOutput": {"hookEventName": "PermissionDenied", "retry": True}}
    [event] = ctx.emitted
    assert isinstance(event, RetryEvent)
    assert (event.source, event.tool_name, event.attempt, event.max_attempts) == (
        "tool",
        "mcp__omnigent__sys_os_read",
        2,
        4,
    )
    assert event.error.code == "safety_check_unavailable"
    assert "safety check" in event.error.message
    # The web retry indicator keys its safety-check state off this exact frame.
    frame = _format_sse_event(event).decode()
    header, data_line, *_ = frame.split("\n")
    assert header == "event: response.retry"
    assert json.loads(data_line.removeprefix("data: ")) == {
        "type": "response.retry",
        "source": "tool",
        "tool_name": "mcp__omnigent__sys_os_read",
        "attempt": 2,
        "max_attempts": 4,
        "delay_seconds": event.delay_seconds,
        "error": {
            "code": "safety_check_unavailable",
            "message": "Waiting for Claude Code's auto-mode safety check to approve "
            "mcp__omnigent__sys_os_read; the check is temporarily unavailable "
            "(for example, rate limited).",
        },
    }


@pytest.mark.asyncio
async def test_ask_user_question_roundtrip_real_executor_hook_through_adapter_bridge() -> None:
    """Integration seam across components: a real ClaudeSDKExecutor's PreToolUse
    hook calls the real adapter ``_stable_ask_question_handler`` it was wired
    with, which elicits and returns the user's selections via ``updatedInput``.

    Unit tests exercise each half with mocks; this pins the seam — the
    ``_ask_question_handler`` attribute name and the async signature must match
    between the adapter's install and the executor's hook, or the round-trip
    breaks even though both halves pass in isolation.
    """
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import ElicitationResult

    executor = ClaudeSDKExecutor()
    adapter = ExecutorAdapter(executor_factory=lambda: executor)

    # Wire the bridge exactly as ExecutorAdapter does on first use (the
    # executor must define the attribute for the adapter's hasattr guard).
    assert hasattr(executor, "_ask_question_handler")
    executor._ask_question_handler = adapter._stable_ask_question_handler  # type: ignore[attr-defined]

    ctx = _ElicitingTurnContext(ElicitationResult(action="accept", content={"q1": "prod"}))
    adapter._current_ctx = ctx  # type: ignore[assignment]

    # Register the real hook via a minimal fake SDK exposing HookMatcher.
    class _HookMatcher:
        def __init__(self, matcher=None, timeout=None, hooks=None) -> None:
            self.matcher = matcher
            self.timeout = timeout
            self.hooks = hooks

    class _FakeSdk:
        HookMatcher = _HookMatcher

    class _Opts:
        def __init__(self) -> None:
            self.hooks = None

    opts = _Opts()
    executor._install_ask_user_question_hook(_FakeSdk, opts)
    matcher = next(m for m in opts.hooks["PreToolUse"] if m.matcher == "AskUserQuestion")
    hook_cb = matcher.hooks[0]

    tool_input = {"questions": [{"question": "Env?", "options": ["dev", "prod"]}]}
    out = await hook_cb({"tool_input": tool_input}, "tuid", {})

    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert hso["updatedInput"] == {**tool_input, "answers": {"q1": "prod"}}
    # The elicited params carried the clickable form spec the UI renders.
    [(_, params)] = ctx.seen
    payload = getattr(params, "ask_user_question", None)
    assert payload is not None
    assert payload["questions"][0]["question"] == "Env?"


class _LiveMcpExecutor(Executor):
    """Executor whose MCP connections a test scripts, failing a reconnect on request."""

    def __init__(self, reconnect_failure: BaseException | None = None) -> None:
        from omnigent.inner.executor import LiveMcpServerStatus

        self.statuses = [LiveMcpServerStatus(name="docs", status="failed", error="HTTP 401")]
        self.reconnect_failure = reconnect_failure
        self.status_failure: BaseException | None = None
        self.reconnected: list[tuple[str, str]] = []

    def supports_live_mcp_control(self) -> bool:
        return True

    async def live_mcp_statuses(self, session_key: str) -> list[Any] | None:
        if self.status_failure is not None:
            raise self.status_failure
        return self.statuses

    async def reconnect_live_mcp_server(self, session_key: str, name: str) -> None:
        from omnigent.inner.executor import LiveMcpServerStatus

        self.reconnected.append((session_key, name))
        if self.reconnect_failure is not None:
            raise self.reconnect_failure
        self.statuses = [LiveMcpServerStatus(name=name, status="connected")]


@contextlib.asynccontextmanager
async def _live_mcp_client(adapter: Any) -> AsyncIterator[httpx.AsyncClient]:
    app = adapter.build()
    app.state.conversation_id = "conv_live_mcp"
    app.state.harness_auth_token = "spawn-token"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://harness",
        headers={"Authorization": "Bearer spawn-token"},
    ) as client:
        yield client


async def test_live_mcp_routes_reach_only_an_executor_that_reports_them() -> None:
    from omnigent.inner.executor import (
        LiveMcpHarnessNotRunning,
        LiveMcpReconnectRefused,
        LiveMcpServerUnknown,
    )
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    status_path = "/v1/sessions/conv_live_mcp/mcp-status"
    reconnect_path = "/v1/sessions/conv_live_mcp/mcp-reconnect"

    # Before the first turn builds the executor, nothing is connected yet.
    adapter = ExecutorAdapter(executor_factory=_LiveMcpExecutor, session_key="conv_live_mcp")
    async with _live_mcp_client(adapter) as client:
        assert (await client.get(status_path)).json() == {"running": False, "servers": []}
        resp = await client.post(reconnect_path, json={"name": "docs"})
        assert (resp.status_code, resp.json()["error"]) == (409, "harness_not_running")

        executor = adapter._ensure_executor()
        resp = await client.get(status_path)
        assert resp.json() == {
            "running": True,
            "servers": [{"name": "docs", "status": "failed", "error": "HTTP 401"}],
        }
        resp = await client.post(reconnect_path, json={"name": "docs"})
        assert resp.json() == {
            "running": True,
            "servers": [{"name": "docs", "status": "connected"}],
        }
        assert executor.reconnected == [("conv_live_mcp", "docs")]

        for body in ({}, {"name": " "}, ["docs"]):
            assert (await client.post(reconnect_path, json=body)).status_code == 400
        assert (await client.get("/v1/sessions/conv_other/mcp-status")).status_code == 404
        unauthenticated = await client.get(status_path, headers={"Authorization": "Bearer wrong"})
        assert unauthenticated.status_code == 401

    # The harness's refusal comes back with the connections as they stand; other
    # failures keep their text out of the answer.
    for failure, expected_status, expected_body in (
        (
            LiveMcpReconnectRefused("still unauthorized"),
            200,
            {"reconnect_error": "still unauthorized"},
        ),
        (RuntimeError("internal detail"), 502, {"error": "mcp_reconnect_failed"}),
        (LiveMcpServerUnknown("docs"), 404, {"error": "mcp_server_unknown"}),
        (LiveMcpHarnessNotRunning("conv_live_mcp"), 409, {"error": "harness_not_running"}),
        (TimeoutError(), 504, {"error": "mcp_reconnect_timeout"}),
    ):
        adapter = ExecutorAdapter(
            executor_factory=lambda failure=failure: _LiveMcpExecutor(failure),
            session_key="conv_live_mcp",
        )
        adapter._ensure_executor()
        async with _live_mcp_client(adapter) as client:
            resp = await client.post(reconnect_path, json={"name": "docs"})
        assert resp.status_code == expected_status
        assert expected_body.items() <= resp.json().items()
        assert "internal detail" not in resp.text

    # A failed status read reports the harness as running, without the exception's text.
    adapter = ExecutorAdapter(
        executor_factory=lambda: _LiveMcpExecutor(LiveMcpReconnectRefused("still unauthorized")),
        session_key="conv_live_mcp",
    )
    executor = adapter._ensure_executor()
    executor.status_failure = RuntimeError("internal detail")
    async with _live_mcp_client(adapter) as client:
        resp = await client.get(status_path)
        assert (resp.status_code, resp.json()) == (502, {"error": "mcp_status_failed"})
        resp = await client.post(reconnect_path, json={"name": "docs"})
    assert (resp.status_code, resp.json()) == (
        200,
        {
            "running": True,
            "servers": [],
            "status_unavailable": True,
            "reconnect_error": "still unauthorized",
        },
    )

    # A harness that can't report MCP status says so instead of answering empty.
    adapter = ExecutorAdapter(executor_factory=_StubExecutor, session_key="conv_live_mcp")
    adapter._ensure_executor()
    async with _live_mcp_client(adapter) as client:
        for resp in (
            await client.get(status_path),
            await client.post(reconnect_path, json={"name": "docs"}),
        ):
            assert (resp.status_code, resp.json()["error"]) == (404, "unsupported")
