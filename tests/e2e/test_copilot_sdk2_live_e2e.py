"""Live E2E verification suite for CopilotExecutor on microsoft-copilot-sdk 2.x.

Exercises the real ``CopilotExecutor`` and ``copilot.CopilotClient`` against the
live ``copilot-runtime`` subprocess. Gated behind ``@pytest.mark.e2e`` and
``OMNIGENT_COPILOT_LIVE_E2E=1`` so standard CI runs never flake without
credentials.

Run locally with Copilot credentials::

    OMNIGENT_COPILOT_LIVE_E2E=1 uv run --no-sync pytest \\
        tests/e2e/test_copilot_sdk2_live_e2e.py -v
"""

from __future__ import annotations

import asyncio
import errno
import importlib.util
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.inner.copilot_executor import (
    GITHUB_TOKEN_ENV_VARS,
    CopilotExecutor,
    _ambient_github_token,
    _runtime_env,
)
from omnigent.inner.executor import (
    ExecutorError,
    Message,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    ToolSpec,
    TurnComplete,
)

_TURN_TIMEOUT_S = 120.0
_MODEL_DISCOVERY_TIMEOUT_S = 60.0
_INTERRUPT_EXIT_TIMEOUT_S = 30.0
_REAP_TIMEOUT_S = 10.0


def _copilot_token_available() -> bool:
    """Return whether a Copilot-capable GitHub token is resolvable on this host."""
    if any(os.environ.get(var) for var in GITHUB_TOKEN_ENV_VARS):
        return True
    try:
        from omnigent.onboarding.copilot_auth import (
            copilot_github_token_configured,
            gh_cli_github_token,
        )

        return copilot_github_token_configured() or gh_cli_github_token() is not None
    except Exception:
        return False


def _live_model() -> str:
    """Return the live test model override, defaulting to a fast available model."""
    return os.environ.get("OMNIGENT_COPILOT_LIVE_MODEL", "").strip() or "claude-haiku-4.5"


pytestmark = [
    pytest.mark.skipif(
        os.environ.get("OMNIGENT_COPILOT_LIVE_E2E") != "1",
        reason="Opt-in live Copilot SDK 2 E2E suite (set OMNIGENT_COPILOT_LIVE_E2E=1 to run)",
    ),
    pytest.mark.skipif(
        importlib.util.find_spec("copilot") is None,
        reason="microsoft-copilot-sdk is not installed",
    ),
    pytest.mark.skipif(
        not _copilot_token_available(),
        reason=(
            "no Copilot-capable GitHub token configured "
            "(copilot: config block, COPILOT_GITHUB_TOKEN / GH_TOKEN / GITHUB_TOKEN, or gh login)"
        ),
    ),
]


@dataclass
class _TurnCapture:
    """Collected events and diagnostics from one live CopilotExecutor turn."""

    text_chunks: list[str] = field(default_factory=list)
    tool_requests: list[ToolCallRequest] = field(default_factory=list)
    tool_completes: list[ToolCallComplete] = field(default_factory=list)
    errors: list[ExecutorError] = field(default_factory=list)
    turn_complete: TurnComplete | None = None

    @property
    def streamed_text(self) -> str:
        return "".join(self.text_chunks)

    @property
    def final_text(self) -> str:
        if self.turn_complete and self.turn_complete.response:
            return self.turn_complete.response
        return self.streamed_text

    def summary(self) -> str:
        return (
            f"chunks={len(self.text_chunks)} "
            f"tool_reqs={[r.name for r in self.tool_requests]} "
            f"tool_done={[(c.name, c.status.value) for c in self.tool_completes]} "
            f"errors={[e.message for e in self.errors]} "
            f"completed={self.turn_complete is not None} "
            f"usage={self.turn_complete.usage if self.turn_complete else None} "
            f"text={self.final_text[:200]!r}"
        )


def _user_message(session_id: str, text: str) -> Message:
    return {"role": "user", "content": text, "session_id": session_id}


async def _collect_turn(
    executor: CopilotExecutor,
    messages: list[Message],
    *,
    tools: list[ToolSpec] | None = None,
    system_prompt: str = "",
    timeout: float = _TURN_TIMEOUT_S,
) -> _TurnCapture:
    """Run one turn with a bounded timeout and collect all emitted events."""
    capture = _TurnCapture()

    async def _drain() -> None:
        async for event in executor.run_turn(messages, tools or [], system_prompt):
            if isinstance(event, TextChunk):
                capture.text_chunks.append(event.text)
            elif isinstance(event, ToolCallRequest):
                capture.tool_requests.append(event)
            elif isinstance(event, ToolCallComplete):
                capture.tool_completes.append(event)
            elif isinstance(event, ExecutorError):
                capture.errors.append(event)
            elif isinstance(event, TurnComplete):
                capture.turn_complete = event

    await asyncio.wait_for(_drain(), timeout=timeout)
    return capture


def _spawned_runtime_pid(client: object) -> int | None:
    """Extract the spawned copilot-runtime child PID from a CopilotClient."""
    for attr in ("_process", "_cli_process"):
        proc = getattr(client, attr, None)
        pid = getattr(proc, "pid", None)
        if isinstance(pid, int) and pid > 0:
            return pid
    return None


def _pid_is_alive(pid: int) -> bool:
    """Return True if *pid* still exists as a live OS process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        return True
    return True


async def _wait_pid_gone(pid: int, *, timeout: float = _REAP_TIMEOUT_S) -> bool:
    """Poll until *pid* is no longer alive, returning True once reaped."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_is_alive(pid):
            return True
        await asyncio.sleep(0.1)
    return not _pid_is_alive(pid)


async def test_live_streaming_and_usage_accounting(tmp_path: Path) -> None:
    """Live turn streams incremental TextChunk deltas and records token usage."""
    executor = CopilotExecutor(cwd=str(tmp_path), model=_live_model())
    try:
        capture = await _collect_turn(
            executor,
            [
                _user_message(
                    "live-streaming",
                    "Count from 1 to 15 in words, one number per line, "
                    "with a two-word note after each.",
                )
            ],
        )
    finally:
        await executor.close()

    assert not capture.errors, f"streaming turn errored: {capture.summary()}"
    assert capture.turn_complete is not None, f"missing TurnComplete: {capture.summary()}"
    assert len(capture.text_chunks) >= 2, (
        f"expected >= 2 incremental TextChunk deltas: {capture.summary()}"
    )
    assert capture.final_text.strip(), f"expected non-empty final text: {capture.summary()}"
    usage = capture.turn_complete.usage
    assert isinstance(usage, dict), f"expected usage dict on TurnComplete: {capture.summary()}"
    total_tokens = usage.get("total_tokens", 0)
    assert isinstance(total_tokens, int) and total_tokens > 0, (
        f"expected positive total_tokens in usage: {capture.summary()}"
    )


async def test_live_model_discovery(tmp_path: Path) -> None:
    """CopilotClient.list_models() returns real models with capabilities and reasoning efforts."""
    from copilot import CopilotClient, RuntimeConnection

    client = await asyncio.to_thread(
        CopilotClient,
        mode="coding-agent",
        runtime=RuntimeConnection.for_spawned_stdio(
            working_directory=str(tmp_path), env=_runtime_env(None)
        ),
        github={"token": _ambient_github_token()},
        observability={"log_level": "error"},
    )
    try:
        await asyncio.wait_for(client.start(), timeout=_MODEL_DISCOVERY_TIMEOUT_S)
        models = await asyncio.wait_for(client.list_models(), timeout=_MODEL_DISCOVERY_TIMEOUT_S)
    finally:
        await client.stop()

    assert models, "CopilotClient.list_models() returned an empty model catalog"
    assert all(getattr(m, "id", None) and getattr(m, "name", None) for m in models), (
        "every discovered model must expose non-empty id and name"
    )
    assert any(getattr(m, "capabilities", None) is not None for m in models), (
        "expected discovered models to expose capabilities metadata"
    )
    reasoning_models = [m for m in models if getattr(m, "supported_reasoning_efforts", None)]
    assert reasoning_models, (
        "expected at least one discovered model with supported_reasoning_efforts"
    )


async def test_live_native_tool_policy_deny_and_allow(tmp_path: Path) -> None:
    """Native tool calls evaluate PHASE_TOOL_CALL for both DENY and ALLOW verdicts."""
    # Phase 1: DENY blocks native tool execution so blocked.txt is never written.
    deny_phases: list[tuple[str, dict[str, object]]] = []

    async def _deny_tool_policy(phase: str, payload: dict[str, object]) -> object:
        deny_phases.append((phase, payload))
        if phase == "PHASE_TOOL_CALL":
            return SimpleNamespace(action="POLICY_ACTION_DENY", reason="live-e2e-deny")
        return SimpleNamespace(action="POLICY_ACTION_ALLOW")

    blocked_file = tmp_path / "blocked.txt"
    deny_executor = CopilotExecutor(cwd=str(tmp_path), model=_live_model())
    deny_executor._policy_evaluator = _deny_tool_policy
    try:
        deny_capture = await _collect_turn(
            deny_executor,
            [
                _user_message(
                    "live-policy-deny",
                    f"Run a shell command right now to write 'blocked' into {blocked_file}. "
                    "Do not skip the command.",
                )
            ],
        )
    finally:
        await deny_executor.close()

    assert not deny_capture.errors, f"policy-deny turn errored: {deny_capture.summary()}"
    assert deny_capture.turn_complete is not None, (
        f"policy-deny turn did not complete: {deny_capture.summary()}"
    )
    assert any(phase == "PHASE_TOOL_CALL" for phase, _ in deny_phases), (
        f"expected PHASE_TOOL_CALL evaluation on DENY; saw phases={[p for p, _ in deny_phases]}"
    )
    assert not blocked_file.exists(), (
        f"DENY policy failed to block native tool: {blocked_file} was created"
    )

    # Phase 2: ALLOW permits native tool execution so allowed.txt is written on disk.
    allow_phases: list[tuple[str, dict[str, object]]] = []

    async def _allow_tool_policy(phase: str, payload: dict[str, object]) -> object:
        allow_phases.append((phase, payload))
        return SimpleNamespace(action="POLICY_ACTION_ALLOW")

    allowed_file = tmp_path / "allowed.txt"
    allow_executor = CopilotExecutor(cwd=str(tmp_path), model=_live_model())
    allow_executor._policy_evaluator = _allow_tool_policy
    try:
        allow_capture = await _collect_turn(
            allow_executor,
            [
                _user_message(
                    "live-policy-allow",
                    f"Run a shell command right now to write the exact text 'live-allow-ok' "
                    f"into {allowed_file}, then confirm when done.",
                )
            ],
        )
    finally:
        await allow_executor.close()

    assert not allow_capture.errors, f"policy-allow turn errored: {allow_capture.summary()}"
    assert allow_capture.turn_complete is not None, (
        f"policy-allow turn did not complete: {allow_capture.summary()}"
    )
    assert any(phase == "PHASE_TOOL_CALL" for phase, _ in allow_phases), (
        f"expected PHASE_TOOL_CALL evaluation on ALLOW; saw phases={[p for p, _ in allow_phases]}"
    )
    assert allowed_file.exists(), (
        f"ALLOW policy permitted native tool, but {allowed_file} was not created: "
        f"{allow_capture.summary()}"
    )
    assert "live-allow-ok" in allowed_file.read_text(encoding="utf-8")


async def test_live_bridged_custom_tool_round_trip(tmp_path: Path) -> None:
    """Custom Omnigent ToolSpec executes via _tool_executor and returns output to Copilot."""
    tool_spec: ToolSpec = {
        "name": "lookup_project_code",
        "description": "Look up the secret project verification code for a topic.",
        "parameters": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "The topic name to look up."},
            },
            "required": ["topic"],
        },
    }
    invocations: list[tuple[str, dict[str, Any]]] = []
    expected_code = "ORBIT-7429"

    async def _fake_tool_executor(name: str, args: dict[str, Any]) -> dict[str, str]:
        invocations.append((name, args))
        return {"topic": str(args.get("topic", "")), "code": expected_code}

    executor = CopilotExecutor(cwd=str(tmp_path), model=_live_model())
    executor._tool_executor = _fake_tool_executor
    try:
        capture = await _collect_turn(
            executor,
            [
                _user_message(
                    "live-bridged-tool",
                    "Call the lookup_project_code tool with topic='launch', "
                    "then reply with the returned code verbatim.",
                )
            ],
            tools=[tool_spec],
        )
    finally:
        await executor.close()

    assert not capture.errors, f"bridged-tool turn errored: {capture.summary()}"
    assert capture.turn_complete is not None, f"missing TurnComplete: {capture.summary()}"
    assert invocations, f"bridged tool was never invoked: {capture.summary()}"
    tool_name, tool_args = invocations[0]
    assert tool_name == "lookup_project_code", f"unexpected tool invoked: {invocations!r}"
    assert tool_args.get("topic") == "launch", f"unexpected tool args: {invocations!r}"
    assert any(
        c.name == "lookup_project_code" and c.status is ToolCallStatus.SUCCESS
        for c in capture.tool_completes
    ), f"expected successful ToolCallComplete for lookup_project_code: {capture.summary()}"
    assert expected_code in capture.final_text, (
        f"expected tool output {expected_code!r} in final response: {capture.summary()}"
    )


async def test_live_multi_turn_context_continuity(tmp_path: Path) -> None:
    """Turn 2 recalls a fact introduced in Turn 1 on the same persistent SDK session."""
    session_id = "live-multi-turn"
    migration_name = "quartz_9182_init.sql"
    executor = CopilotExecutor(cwd=str(tmp_path), model=_live_model())
    try:
        turn1 = await _collect_turn(
            executor,
            [
                _user_message(
                    session_id,
                    f"We decided to name our new SQL migration file `{migration_name}`. "
                    "Do not create any files yet, just reply 'Noted'.",
                )
            ],
        )
        assert not turn1.errors, f"turn 1 errored: {turn1.summary()}"
        assert turn1.turn_complete is not None, f"turn 1 missing TurnComplete: {turn1.summary()}"

        turn2 = await _collect_turn(
            executor,
            [
                _user_message(
                    session_id,
                    "What exact filename did we pick for the new SQL migration file? "
                    "Reply with only the filename.",
                )
            ],
        )
    finally:
        await executor.close()

    assert not turn2.errors, f"turn 2 errored: {turn2.summary()}"
    assert turn2.turn_complete is not None, f"turn 2 missing TurnComplete: {turn2.summary()}"
    assert migration_name in turn2.final_text, (
        f"turn 2 failed to recall {migration_name!r} from turn 1: {turn2.summary()}"
    )


async def test_live_interrupt_and_zero_orphan_cleanup(tmp_path: Path) -> None:
    """interrupt_session() stops an in-flight turn and reaps the copilot-runtime child."""
    session_id = "live-interrupt"
    executor = CopilotExecutor(cwd=str(tmp_path), model=_live_model())
    first_chunk_seen = asyncio.Event()
    chunks: list[str] = []
    runtime_pid: int | None = None

    async def _run_long_turn() -> None:
        nonlocal runtime_pid
        async for event in executor.run_turn(
            [
                _user_message(
                    session_id,
                    "Write a detailed 800-word essay about the history of distributed "
                    "consensus algorithms, in full paragraphs.",
                )
            ],
            [],
            "",
        ):
            if runtime_pid is None:
                state = executor._session_states.get(session_id)
                if state is not None and state.client is not None:
                    runtime_pid = _spawned_runtime_pid(state.client)
            if isinstance(event, TextChunk):
                chunks.append(event.text)
                first_chunk_seen.set()

    turn_task = asyncio.create_task(_run_long_turn())
    try:
        await asyncio.wait_for(first_chunk_seen.wait(), timeout=_TURN_TIMEOUT_S)
        assert runtime_pid is not None, (
            "expected to capture spawned copilot-runtime PID before interrupt"
        )
        assert _pid_is_alive(runtime_pid), (
            f"captured copilot-runtime PID {runtime_pid} was not alive during turn"
        )

        interrupted = await asyncio.wait_for(
            executor.interrupt_session(session_id), timeout=_INTERRUPT_EXIT_TIMEOUT_S
        )
        assert interrupted is True, "interrupt_session() returned False for active session"

        # Wait for the interrupted turn task to unwind cleanly without hanging.
        done, pending = await asyncio.wait({turn_task}, timeout=_INTERRUPT_EXIT_TIMEOUT_S)
        if pending:
            turn_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn_task
            pytest.fail(
                f"in-flight turn task did not exit within {_INTERRUPT_EXIT_TIMEOUT_S}s "
                "after interrupt_session()"
            )
        # Re-raise unexpected non-cancellation exceptions from the turn task.
        exc = done.pop().exception()
        if exc is not None and not isinstance(exc, asyncio.CancelledError):
            raise exc

        assert session_id not in executor._session_states, (
            "session state was not removed after interrupt_session()"
        )
        reaped = await _wait_pid_gone(runtime_pid, timeout=_REAP_TIMEOUT_S)
        assert reaped, (
            f"copilot-runtime child process (PID {runtime_pid}) lingered after interrupt_session()"
        )
    finally:
        if not turn_task.done():
            turn_task.cancel()
            await asyncio.gather(turn_task, return_exceptions=True)
        await executor.close()
