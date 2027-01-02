"""DeepSeek Harness executor against a scripted ``dsh --profile sdk`` peer.

The peer here answers the real wire: newline-delimited JSON-RPC 2.0, the eight
client methods, the six notifications, and both inbound decision requests. Only
the initialize-teardown scenario spawns a real child; the rest runs in-process.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from omnigent.inner import deepseek_executor
from omnigent.inner.deepseek_executor import (
    DeepSeekExecutor,
    DeepSeekRoute,
    build_session_overlay,
    mcp_server_rows,
    resolve_route,
)
from omnigent.inner.executor import (
    CompactionComplete,
    CompactionStarted,
    ExecutorConfig,
    ExecutorError,
    ReasoningChunk,
    SubAgentCompleted,
    SubAgentStarted,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    TurnComplete,
)
from tests._helpers.polling import poll_until_async


def _run(coro):
    """Run *coro*, then reap the session's reader tasks inside the same loop.

    The executor's reader outlives a turn by design; cancelling it here keeps a
    pending read from being reported as an ignored coroutine once the loop is
    closed.
    """
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.close()


# ── the scripted peer ────────────────────────────────────────────────────────


class _PeerStdin:
    """The pipe the executor writes client frames into."""

    def __init__(self, peer: _ScriptedPeer) -> None:
        self._peer = peer
        self.closed = False

    def write(self, data: bytes) -> None:
        self._peer.feed_client_bytes(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    def is_closing(self) -> bool:
        return self.closed

    async def wait_closed(self) -> None:
        return None


class _PeerStdout:
    """The pipe the executor reads server frames from."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._eof = False

    def push(self, payload: dict[str, Any]) -> None:
        self._queue.put_nowait((json.dumps(payload) + "\n").encode("utf-8"))

    def eof(self) -> None:
        self._eof = True
        self._queue.put_nowait(b"")

    async def read(self, _n: int) -> bytes:
        return await self._queue.get()


class _EmptyPipe:
    async def read(self, _n: int) -> bytes:
        await asyncio.Event().wait()
        return b""


class _ScriptedPeer:
    """One ``dsh --profile sdk`` conversation, scripted per method.

    :param events: Session events pushed after each ``session/prompt``.
    :param resume_ok: Whether ``session/resume`` succeeds (warm reattach).
    :param inbound: Server-to-client requests pushed before the events.
    """

    def __init__(
        self,
        *,
        events: list[dict[str, Any]] | None = None,
        resume_ok: bool = False,
        inbound: list[dict[str, Any]] | None = None,
        answer_prompt: bool = True,
        go_idle: bool = True,
        answer_shutdown: bool = True,
    ) -> None:
        self.stdin = _PeerStdin(self)
        self.stdout = _PeerStdout()
        self.stderr = _EmptyPipe()
        self.returncode: int | None = None
        self.terminated = False
        # Above Linux's PID_MAX_LIMIT (2**22), so the real terminate_tree these
        # tests reach can never signal a live process on the test machine.
        self.pid = 2**22 + 1
        self.requests: list[dict[str, Any]] = []
        self.argv: list[str] = []
        self.env: dict[str, str] = {}
        self.answers: list[dict[str, Any]] = []
        self._events = list(events or [])
        self._resume_ok = resume_ok
        self._inbound = list(inbound or [])
        self._answer_prompt = answer_prompt
        self._go_idle = go_idle
        self._answer_shutdown = answer_shutdown
        self._session_id: str | None = None
        self._buffer = bytearray()
        self._next_inbound_id = 0
        self.on_prompt: Any = None
        self.emit_idle_before_prompt_ack: bool = False

    # -- the executor's side of the pipe
    def feed_client_bytes(self, data: bytes) -> None:
        self._buffer.extend(data)
        while b"\n" in self._buffer:
            index = self._buffer.find(b"\n")
            line = bytes(self._buffer[:index]).decode("utf-8")
            del self._buffer[: index + 1]
            if line.strip():
                self._handle(json.loads(line))

    def _handle(self, frame: dict[str, Any]) -> None:
        method = frame.get("method")
        if method is None:  # a response to one of our inbound requests
            self.answers.append(frame)
            return
        self.requests.append(frame)
        request_id = frame.get("id")
        params = frame.get("params") or {}
        if method == "initialize":
            self.stdout.push(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "serverInfo": {
                            "name": "deepseek-harness-sdk-runtime",
                            "version": "0.2.3-alpha.4",
                        }
                    },
                }
            )
            return
        if method == "session/resume":
            if self._resume_ok:
                self._session_id = params.get("sessionId")
                self.stdout.push({"jsonrpc": "2.0", "id": request_id, "result": {}})
            else:
                self.stdout.push(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32603, "message": "unknown SDK session"},
                    }
                )
            return
        if method == "session/prompt":
            self._session_id = params.get("sessionId")
            if self.on_prompt is not None:
                self.on_prompt()
            if not self._answer_prompt:
                return
            if self.emit_idle_before_prompt_ack:
                self.emit_idle_before_prompt_ack = False
                self.stdout.push(
                    {
                        "jsonrpc": "2.0",
                        "method": "session.status",
                        "params": {"sessionId": self._session_id, "status": "idle"},
                    }
                )
            self.stdout.push(
                {"jsonrpc": "2.0", "id": request_id, "result": {"messageId": "msg-1"}}
            )
            for request in self._inbound:
                self._push_inbound(request)
            for event in self._events:
                self._push_event(event)
            if self._go_idle:
                self.stdout.push(
                    {
                        "jsonrpc": "2.0",
                        "method": "session.status",
                        "params": {"sessionId": self._session_id, "status": "idle"},
                    }
                )
            return
        if method == "shutdown":
            if self._answer_shutdown:
                self.stdout.push({"jsonrpc": "2.0", "id": request_id, "result": {}})
            return
        self.stdout.push(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32601, "message": f"unsupported {method}"},
            }
        )

    def _push_inbound(self, request: dict[str, Any]) -> None:
        self._next_inbound_id += 1
        self.stdout.push(
            {
                "jsonrpc": "2.0",
                "id": f"req_{self._next_inbound_id}",
                "method": request["method"],
                "params": {"sessionId": self._session_id, **request["params"]},
            }
        )

    def _push_event(self, event: dict[str, Any]) -> None:
        if event.get("inbound"):
            self._push_inbound({"method": event["inbound"], "params": event.get("params", {})})
            return
        if event.get("status_for"):
            self.stdout.push(
                {
                    "jsonrpc": "2.0",
                    "method": "session.status",
                    "params": {"sessionId": event["status_for"], "status": "idle"},
                }
            )
            return
        if event.get("notification"):
            self.stdout.push(
                {
                    "jsonrpc": "2.0",
                    "method": event["notification"],
                    "params": {"parentSessionId": self._session_id, **event["params"]},
                }
            )
            return
        self.stdout.push(
            {
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {"sessionId": self._session_id, "event": event},
            }
        )

    # -- process surface
    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = -9

    async def wait(self) -> int:
        return self.returncode or 0


def _event(kind: str, data: dict[str, Any], seq: int = 0) -> dict[str, Any]:
    return {"type": kind, "seq": seq, "time": 0, "data": data}


def _assistant(text: str = "", reasoning: str = "", usage: dict[str, int] | None = None):
    content: list[dict[str, Any]] = []
    if reasoning:
        content.append({"type": "reasoning", "text": reasoning})
    if text:
        content.append({"type": "text", "text": text})
    data: dict[str, Any] = {
        "turn": 0,
        "step": 0,
        "message": {"id": "a1", "role": "assistant", "content": content},
        # The same content in packed form; rendering it too would duplicate.
        "stream": [{"kind": "text", "text": text}],
    }
    if usage is not None:
        data["usage"] = usage
    return _event("assistant/message", data)


_TURN_END = _event("turn/end", {"turn": 0, "reason": {"kind": "completed"}})


#: The peer the patched spawn seam hands back, set per test by :func:`_executor`.
_PEER: dict[str, _ScriptedPeer] = {}
#: Executors a test built, closed at teardown so no session scratch dir is left.
_BUILT: list[DeepSeekExecutor] = []


@pytest.fixture(autouse=True)
def _patch_spawn(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Replace this module's spawn seam so no ``dsh`` process is started.

    Patching the module-local function keeps the stub out of the real
    ``asyncio`` singleton, which would leak into every other test.
    """

    async def fake_exec(program: str, *args: str, **kwargs: Any) -> Any:
        peer = _PEER.get("peer")
        if peer is None:
            raise FileNotFoundError(program)
        peer.argv = [program, *args]
        peer.env = dict(kwargs.get("env") or {})
        return peer

    _PEER.clear()
    _BUILT.clear()
    monkeypatch.setattr(deepseek_executor, "_create_subprocess_exec", fake_exec)
    yield
    # A live session owns a scratch directory holding its overlay and DSH_HOME.
    # The teardown removes those directly: the executor's own close() reaps a
    # process tree, which costs a second per fake peer and proves nothing here.
    for executor in _BUILT:
        for state in executor._session_states.values():
            for scratch in (state.tmp_dir, getattr(state.rpc, "_tmp_dir", None)):
                if scratch:
                    shutil.rmtree(scratch, ignore_errors=True)
    _BUILT.clear()


def _executor(peer: _ScriptedPeer, **kwargs: Any) -> DeepSeekExecutor:
    _PEER["peer"] = peer
    executor = DeepSeekExecutor(
        dsh_path="/nonexistent/dsh",
        cwd="/tmp",
        env={"HOME": "/tmp", "PATH": "/usr/bin"},
        omnigent_mcp=False,
        **kwargs,
    )
    _BUILT.append(executor)
    return executor


async def _collect(
    executor: DeepSeekExecutor,
    messages: list[dict[str, Any]] | None = None,
    tools: list[dict[str, Any]] | None = None,
    config: ExecutorConfig | None = None,
) -> list[Any]:
    events: list[Any] = []
    async for event in executor.run_turn(
        messages or [{"role": "user", "content": "hi", "session_id": "s1"}],
        tools or [],
        "You are a test agent.",
        config,
    ):
        events.append(event)
    return events


# ── overlay, route and translation units ────────────────────────────────────


def test_overlay_mounts_a_gateway_route_with_compaction_and_mcp() -> None:
    official_entries = build_session_overlay(route=DeepSeekRoute(), instructions=None)
    official_ids = [entry.get("id") for entry in official_entries]
    assert "agent-default-model" in official_ids
    assert "compaction-basic" not in official_ids
    assert not any("insert" in entry for entry in official_entries)

    route = resolve_route(
        model="qwen3.8-27b",
        base_url="http://127.0.0.1:18001/v1",
        api_key="k",
        context_window=40960,
        max_tokens=8192,
    )
    servers = mcp_server_rows(
        [
            {
                "name": "omnigent",
                "command": "/usr/bin/python3",
                "args": ["-I", "-m", "bridge", "serve-mcp"],
                "env": [{"name": "PYTHONUNBUFFERED", "value": "1"}],
            }
        ]
    )
    entries = build_session_overlay(
        route=route, instructions="Follow the project conventions.", mcp_servers=servers
    )

    inserts = [entry for entry in entries if "insert" in entry]
    assert len(inserts) == 1
    # An insert item carries no sibling override keys: the loader applies the
    # insert and returns before reading them.
    assert set(inserts[0]) == {"insert"}
    rows = inserts[0]["insert"]
    provider_row = next(row for row in rows if row["name"].endswith("llm-pi-ai/provider"))
    config = provider_row["config"]
    assert config["baseURL"] == "http://127.0.0.1:18001/v1"
    assert config["apiKeyEnv"] == "OMNIGENT_DSH_GATEWAY_KEY"
    assert "apiKey" not in config
    assert config["defaultContextWindow"] == 40960
    assert config["defaultMaxTokens"] == 8192
    mcp_row = next(row for row in rows if row["name"].endswith("mcp-manager/server"))
    assert mcp_row["config"]["serverName"] == "omnigent"
    assert mcp_row["config"]["transport"] == "stdio"
    assert mcp_row["config"]["env"] == {"PYTHONUNBUFFERED": "1"}
    assert "enabled" not in mcp_row["config"]

    compaction = next(entry for entry in entries if entry.get("id") == "compaction-basic")
    # The plugin default headroom of 65536 would disable compaction on a 40k
    # window, so the headroom follows the window.
    assert compaction["config"]["headroomTokens"] == 8192
    assert compaction["config"]["thresholdRatio"] == 0.78
    # Targeting ``mcp`` instead of ``mcp-manager`` would silently do nothing.
    assert not any(entry.get("id") == "mcp" for entry in entries)
    prompt_row = next(entry for entry in entries if entry.get("id") == "system-prompt")
    assert prompt_row["config"]["personaSuffix"] == "Follow the project conventions."
    assert {"id": "tool-plugin-manager", "disabled": True} in entries
    assert {"id": "action-cards", "config": {"enabled": False}} in entries
    assert "reasoningEfforts" not in config["models"][0]

    reasoning_entries = build_session_overlay(
        route=route, instructions=None, reasoning=True, max_tokens_override=16384
    )
    reasoning_cfg = reasoning_entries[0]["insert"][0]["config"]
    assert reasoning_cfg["defaultMaxTokens"] == 16384
    assert reasoning_cfg["models"][0]["maxTokens"] == 16384
    efforts = reasoning_cfg["models"][0]["reasoningEfforts"]
    assert (efforts["off"], efforts["medium"], efforts["xhigh"]) == ("none", "medium", "xhigh")


def test_wrapper_validates_gateway_route_and_propagates_token_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wrapper rejects malformed gateway URLs, missing models, and reconciles token caps."""
    from omnigent.errors import OmnigentError
    from omnigent.inner import deepseek_harness

    for bad_url in ("https://[", "https://host:port/v1"):
        monkeypatch.setenv("HARNESS_DEEPSEEK_BASE_URL", bad_url)
        with pytest.raises(OmnigentError):
            deepseek_harness._build_deepseek_executor()

    monkeypatch.setenv("HARNESS_DEEPSEEK_BASE_URL", "http://127.0.0.1:18001/v1/")
    monkeypatch.delenv("HARNESS_DEEPSEEK_MODEL", raising=False)
    monkeypatch.setenv("OMNIGENT_DSH_PATH", "/fake/dsh")
    modelless_exec = deepseek_harness._build_deepseek_executor()
    assert isinstance(modelless_exec, DeepSeekExecutor)
    _BUILT.append(modelless_exec)
    missing_model_events = _run(_collect(modelless_exec))
    assert (
        isinstance(missing_model_events[0], ExecutorError)
        and missing_model_events[0].retryable is False
        and "requires an explicit model ID" in missing_model_events[0].message
    )

    monkeypatch.setenv("HARNESS_DEEPSEEK_MODEL", "qwen3.8-27b")
    monkeypatch.setenv("HARNESS_DEEPSEEK_CONTEXT_WINDOW", "49152")
    monkeypatch.setenv("HARNESS_DEEPSEEK_MAX_TOKENS", "6144")
    monkeypatch.setenv("OMNIGENT_DSH_PATH", "/fake/dsh")
    executor = deepseek_harness._build_deepseek_executor()
    assert isinstance(executor, DeepSeekExecutor)
    _BUILT.append(executor)
    route = executor._route
    assert route is not None
    assert route.base_url == "http://127.0.0.1:18001/v1"
    assert route.mounts_provider is True
    assert (route.model, route.context_window, route.max_tokens) == ("qwen3.8-27b", 49152, 6144)

    peer1 = _ScriptedPeer(events=[_assistant(text="route cap"), _TURN_END])
    peer2 = _ScriptedPeer(events=[_assistant(text="adapter cap"), _TURN_END], resume_ok=True)
    peer3 = _ScriptedPeer(events=[_assistant(text="direct cap"), _TURN_END], resume_ok=True)

    async def scenario() -> tuple[
        list[Any], list[Any], list[Any], list[Any], list[Any], list[Any]
    ]:
        _PEER["peer"] = peer1
        e1 = await _collect(executor)
        ov1 = yaml.safe_load(Path(peer1.argv[4]).read_text(encoding="utf-8"))
        _PEER["peer"] = peer2
        e2 = await _collect(executor, config=ExecutorConfig(extra={"max_tokens": 12288}))
        ov2 = yaml.safe_load(Path(peer2.argv[4]).read_text(encoding="utf-8"))
        _PEER["peer"] = peer3
        e3 = await _collect(
            executor,
            config=ExecutorConfig(max_tokens=2048, extra={"max_tokens": 12288}),
        )
        bad = await _collect(executor, config=ExecutorConfig(extra={"max_tokens": 0}))
        return e1, ov1, e2, ov2, e3, bad

    e1, overlay1, e2, overlay2, e3, bad = _run(scenario())
    assert "".join(e.text for e in e1 if isinstance(e, TextChunk)) == "route cap"
    assert "".join(e.text for e in e2 if isinstance(e, TextChunk)) == "adapter cap"
    assert "".join(e.text for e in e3 if isinstance(e, TextChunk)) == "direct cap"

    init1 = next(r for r in peer1.requests if r["method"] == "initialize")
    assert init1["params"]["maxTokens"] == 6144
    assert overlay1[0]["insert"][0]["config"]["defaultContextWindow"] == 49152
    assert overlay1[0]["insert"][0]["config"]["defaultMaxTokens"] == 6144

    # Adapter extra["max_tokens"] overrides route cap and lifts the mounted model ceiling.
    init2 = next(r for r in peer2.requests if r["method"] == "initialize")
    assert init2["params"]["maxTokens"] == 12288
    assert overlay2[0]["insert"][0]["config"]["defaultMaxTokens"] == 12288

    # Direct ExecutorConfig.max_tokens wins over extra["max_tokens"].
    init3 = next(r for r in peer3.requests if r["method"] == "initialize")
    assert init3["params"]["maxTokens"] == 2048

    assert isinstance(bad[0], ExecutorError) and bad[0].retryable is False


def test_declared_env_passthrough_reaches_dsh_while_preserving_cleaner_denylist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wrapper -> executor -> subprocess forwards declared passthrough and strips secrets."""
    from omnigent.inner import deepseek_harness
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.runner.identity import RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR
    from omnigent.runtime.workflow import _serialize_os_env

    os_spec = OSEnvSpec(
        sandbox=OSEnvSandboxSpec(
            type="none",
            env_passthrough=[
                "EXAMPLE_TOOL_TOKEN",
                RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR,
            ],
        )
    )
    payload = _serialize_os_env(os_spec)
    assert payload is not None
    monkeypatch.setenv(deepseek_harness._ENV_OS_ENV, payload)
    monkeypatch.setenv("OMNIGENT_DSH_PATH", "/fake/dsh")
    monkeypatch.setenv("EXAMPLE_TOOL_TOKEN", "allowed-tool-secret")
    monkeypatch.setenv("UNDECLARED_TOOL_TOKEN", "must-not-leak")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-host-secret")
    monkeypatch.setenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, "runner-control-plane-secret")

    executor = deepseek_harness._build_deepseek_executor()
    assert isinstance(executor, DeepSeekExecutor)
    _BUILT.append(executor)
    peer = _ScriptedPeer(events=[_assistant(text="env ok"), _TURN_END])
    _PEER["peer"] = peer
    events = _run(_collect(executor))

    assert isinstance(events[-1], TurnComplete)
    assert peer.env.get("EXAMPLE_TOOL_TOKEN") == "allowed-tool-secret"
    assert "UNDECLARED_TOOL_TOKEN" not in peer.env
    assert "AWS_SECRET_ACCESS_KEY" not in peer.env
    assert RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR not in peer.env


# ── the turn, end to end against the peer ───────────────────────────────────


@pytest.mark.parametrize(
    ("base_url", "requested_effort", "expected_wire_effort"),
    [
        (None, None, None),
        (None, "medium", "low"),
        (None, "xhigh", "max"),
        ("http://127.0.0.1:18001/v1", "none", "off"),
        ("http://127.0.0.1:18001/v1", "medium", "medium"),
    ],
)
def test_handshake_declares_both_inbound_capabilities(
    base_url: str | None, requested_effort: str | None, expected_wire_effort: str | None
) -> None:
    peer = _ScriptedPeer(events=[_assistant(text="hello"), _TURN_END])
    route = (
        resolve_route(model="qwen3.8-27b", base_url=base_url, api_key="k")
        if base_url is not None
        else None
    )
    executor = _executor(peer, route=route)
    config = (
        ExecutorConfig(model=None, extra={"reasoning_effort": requested_effort})
        if requested_effort is not None
        else None
    )
    events = _run(_collect(executor, config=config))

    initialize = next(r for r in peer.requests if r["method"] == "initialize")
    params = initialize["params"]
    assert params["provider"] == (
        "omnigent-gateway" if base_url is not None else "deepseek-official"
    )
    assert params["model"] == ("qwen3.8-27b" if base_url is not None else "deepseek-flash")
    assert params["approvalRequests"] is True
    assert params["capabilities"] == {"userQuestions": True}
    assert params["cwd"] == "/tmp"
    assert params.get("reasoningEffort") == expected_wire_effort
    if expected_wire_effort is None:
        assert "reasoningEffort" not in params
    assert "".join(e.text for e in events if isinstance(e, TextChunk)) == "hello"
    assert isinstance(events[-1], TurnComplete)


def test_unknown_reasoning_effort_fails_before_spawn() -> None:
    unspawned_peer = _ScriptedPeer(events=[])
    bad = _run(
        _collect(
            _executor(unspawned_peer),
            config=ExecutorConfig(model=None, extra={"reasoning_effort": "turbo"}),
        )
    )
    assert isinstance(bad[0], ExecutorError) and bad[0].retryable is False
    assert unspawned_peer.requests == []


def test_reasoning_and_text_render_once_each() -> None:
    peer = _ScriptedPeer(
        events=[
            _assistant(
                text="the answer",
                reasoning="thinking",
                usage={"inputTokens": 10, "outputTokens": 3},
            ),
            _TURN_END,
        ]
    )
    events = _run(_collect(_executor(peer)))

    reasoning = [event for event in events if isinstance(event, ReasoningChunk)]
    text = [event for event in events if isinstance(event, TextChunk)]
    assert [chunk.delta for chunk in reasoning] == ["thinking"]
    assert [chunk.text for chunk in text] == ["the answer"]
    complete = events[-1]
    assert isinstance(complete, TurnComplete)
    assert complete.response == "the answer"
    assert complete.usage == {
        "input_tokens": 10,
        "output_tokens": 3,
        "total_tokens": 13,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }


def test_usage_sums_every_step_of_a_tool_loop() -> None:
    peer = _ScriptedPeer(
        events=[
            _assistant(
                text="step one",
                usage={
                    "inputTokens": 10,
                    "outputTokens": 2,
                    "cacheReadTokens": 5,
                    "cacheWriteTokens": 2,
                },
            ),
            _assistant(text="empty usage ignored", usage={"inputTokens": 0}),
            _assistant(text="step two", usage={"inputTokens": 20, "outputTokens": 5}),
            _TURN_END,
        ]
    )
    events = _run(_collect(_executor(peer)))
    complete = events[-1]
    assert isinstance(complete, TurnComplete)
    assert complete.usage == {
        "input_tokens": 37,
        "output_tokens": 7,
        "total_tokens": 44,
        "cache_read_input_tokens": 5,
        "cache_creation_input_tokens": 2,
    }


def test_tool_cards_pair_on_the_harness_call_id() -> None:
    peer = _ScriptedPeer(
        events=[
            _event(
                "tool/call",
                {
                    "turn": 0,
                    "step": 0,
                    "callId": "call-1",
                    "name": "mcp__omnigent__web_search",
                    "arguments": '{"query": "omnigent"}',
                },
            ),
            _event(
                "tool/result",
                {
                    "turn": 0,
                    "step": 0,
                    "message": {
                        "role": "tool",
                        "toolCallId": "call-1",
                        "content": [{"type": "text", "text": "ok"}],
                    },
                },
            ),
            _event(
                "tool/call",
                {"turn": 0, "step": 1, "callId": "call-2", "name": "bash", "arguments": "{}"},
            ),
            _assistant(text="done"),
            _TURN_END,
        ]
    )
    tools = [{"name": "web_search", "description": "", "parameters": {}}]
    events = _run(_collect(_executor(peer), tools=tools))

    requests = [event for event in events if isinstance(event, ToolCallRequest)]
    assert len(requests) == 2
    assert requests[0].name == "web_search"
    assert requests[0].args == {"query": "omnigent"}
    assert requests[0].metadata["call_id"] == "call-1"
    # Bridged Omnigent tool vs vendor-owned built-in tool execution ownership.
    assert requests[0].metadata["internally_executed"] is False
    assert requests[1].name == "bash"
    assert requests[1].metadata["internally_executed"] is True
    completion = next(event for event in events if isinstance(event, ToolCallComplete))
    assert completion.metadata["call_id"] == "call-1"
    assert completion.status is ToolCallStatus.SUCCESS


@pytest.mark.parametrize("compaction_error", [None, "overflow"])
def test_compaction_bracket_becomes_start_and_complete(
    compaction_error: str | None,
) -> None:
    bracket = [_event("compaction/start", {"compactionId": "c1", "turn": 0})]
    if compaction_error is None:
        bracket.append(
            _event(
                "compaction/summary",
                {
                    "compactionId": "c1",
                    "summary": [{"type": "text", "text": "we discussed tests"}],
                    "shadowedTokenCount": 4096,
                },
            )
        )
        bracket.append(_event("compaction/end", {"compactionId": "c1", "turn": 0}))
    else:
        bracket.append(
            _event("compaction/end", {"compactionId": "c1", "turn": 0, "error": compaction_error})
        )
    peer = _ScriptedPeer(events=[*bracket, _assistant(text="carrying on"), _TURN_END])
    events = _run(_collect(_executor(peer)))
    assert any(isinstance(event, CompactionStarted) for event in events)
    if compaction_error is None:
        complete = next(event for event in events if isinstance(event, CompactionComplete))
        assert complete.summary == "we discussed tests"
        assert complete.token_count == 4096
    else:
        assert not any(isinstance(event, CompactionComplete) for event in events)
    assert isinstance(events[-1], TurnComplete)


def test_a_child_session_going_idle_does_not_end_the_turn() -> None:
    """Child subagent lifecycle rows surface while child idle frames cannot end the parent turn."""
    peer = _ScriptedPeer(
        events=[
            {"notification": "subagent.started", "params": {"childSessionId": "child-1"}},
            {"status_for": "child-1"},
            {
                "notification": "subagent.finished",
                "params": {
                    "childSessionId": "child-1",
                    "agentId": "reviewer",
                    "status": "ok",
                    "lastAssistantMessage": [{"type": "text", "text": "reviewed"}],
                },
            },
            _assistant(text="after the child finished"),
            _TURN_END,
        ]
    )
    events = _run(_collect(_executor(peer)))
    started = next(event for event in events if isinstance(event, SubAgentStarted))
    finished = next(event for event in events if isinstance(event, SubAgentCompleted))
    assert started.child_key == "child-1"
    assert (finished.child_key, finished.ok, finished.summary) == ("child-1", True, "reviewed")
    text = "".join(event.text for event in events if isinstance(event, TextChunk))
    assert text == "after the child finished"
    assert isinstance(events[-1], TurnComplete)


def test_turn_error_is_reported_with_the_usage_seen_so_far() -> None:
    peer = _ScriptedPeer(
        events=[
            _assistant(text="partial", usage={"inputTokens": 7, "outputTokens": 1}),
            _event(
                "turn/end",
                {"turn": 0, "reason": {"kind": "error", "error": {"name": "LlmFailure"}}},
            ),
        ]
    )
    events = _run(_collect(_executor(peer)))
    error = events[-1]
    assert isinstance(error, ExecutorError)
    assert error.retryable is True
    assert error.usage is not None
    assert error.usage["input_tokens"] == 7


def test_transport_eof_before_prompt_transmission_is_undelivered() -> None:
    """EOF before session/prompt bytes are transmitted is provably replay-safe."""
    first_peer = _ScriptedPeer(events=[_assistant(text="first"), _TURN_END])
    executor = _executor(first_peer)

    async def scenario() -> list[Any]:
        await _collect(executor, messages=[{"role": "user", "content": "one", "session_id": "s1"}])
        # Close stdin on the live session before the next turn writes its prompt.
        state = executor._session_states["s1"]
        assert state.rpc is not None and state.rpc.process is not None
        state.rpc.process.stdin.close()
        return await _collect(
            executor,
            messages=[
                {"role": "user", "content": "one", "session_id": "s1"},
                {"role": "assistant", "content": "first", "session_id": "s1"},
                {"role": "user", "content": "two", "session_id": "s1"},
            ],
        )

    events = _run(scenario())
    error = events[-1]
    assert isinstance(error, ExecutorError)
    assert error.undelivered is True
    assert error.retryable is True


def test_transport_eof_after_prompt_transmission_or_ack_is_not_undelivered() -> None:
    """Once session/prompt is written, acknowledged, or streamed, EOF is not replay-safe."""
    for mode in ("before_ack", "after_ack", "after_output"):
        peer = _ScriptedPeer(
            events=[_assistant(text="partial")] if mode == "after_output" else [],
            answer_prompt=mode != "before_ack",
            go_idle=False,
        )
        executor = _executor(peer)

        async def scenario(
            ex: DeepSeekExecutor = executor,
            p: _ScriptedPeer = peer,
            variant: str = mode,
        ) -> list[Any]:
            events: list[Any] = []
            ready = asyncio.Event()
            if variant != "after_output":
                p.on_prompt = ready.set

            async def drain() -> None:
                async for event in ex.run_turn(
                    [{"role": "user", "content": "hi", "session_id": "s1"}], [], "prompt", None
                ):
                    events.append(event)
                    if variant == "after_output" and isinstance(event, TextChunk):
                        ready.set()

            task = asyncio.create_task(drain())
            await asyncio.wait_for(ready.wait(), timeout=2.0)
            p.stdout.eof()
            await task
            return events

        events = _run(scenario())
        error = events[-1]
        assert isinstance(error, ExecutorError)
        assert error.undelivered is False
        assert error.retryable is True
        if mode == "after_output":
            assert any(isinstance(event, TextChunk) for event in events)


# ── policies, elicitation and questions ─────────────────────────────────────


def _real_policy_evaluator(
    verdict: str, *, reason: str = "", seen: list[tuple[str, dict[str, Any]]] | None = None
) -> Any:
    """Build an evaluator backed by Omnigent's real ``PolicyEngine``."""
    from omnigent.policies.function import FunctionPolicy
    from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload
    from omnigent.runtime.policies.engine import PolicyEngine
    from omnigent.server.routes._sessions.helpers import _build_evaluation_context
    from omnigent.spec.types import FunctionPolicySpec, Phase

    def rule(event: dict[str, Any], _config: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {"result": verdict}
        if reason:
            out["reason"] = reason
        return out

    engine = PolicyEngine(
        policies=[FunctionPolicy(FunctionPolicySpec(name="test_policy", on=None), rule)],
        label_defs={},
        ask_timeout=60,
        conversation_id="conv_deepseek_test",
        initial_labels={},
        conversation_store=None,
    )

    async def evaluate(phase: str, data: dict[str, Any]) -> PolicyVerdictPayload:
        if seen is not None:
            seen.append((phase, data))
        ctx = _build_evaluation_context(Phase.TOOL_CALL, data, {"type": phase, "data": data})
        res = await engine.evaluate(ctx)
        return PolicyVerdictPayload(action=f"POLICY_ACTION_{res.action.name}", reason=res.reason)

    return evaluate


def test_a_denying_policy_rejects_without_asking_the_user() -> None:
    peer = _ScriptedPeer(
        events=[_assistant(text="done"), _TURN_END],
        inbound=[{"method": "approval/request", "params": {"toolName": "bash"}}],
    )
    executor = _executor(peer)
    asked: list[str] = []

    async def elicitation(tool_name: str, _payload: dict[str, Any]) -> bool:
        asked.append(tool_name)
        return True

    executor._policy_evaluator = _real_policy_evaluator("DENY", reason="no shell")  # type: ignore[attr-defined]
    executor._elicitation_handler = elicitation  # type: ignore[assignment]
    _run(_collect(executor))
    assert asked == []
    assert peer.answers[0]["result"] == {"outcome": "rejected"}


def test_approval_forwards_observed_tool_arguments_to_policy_and_card() -> None:
    for approved, expected_outcome in ((True, "allowed-once"), (False, "rejected")):
        peer = _ScriptedPeer(
            events=[
                _event(
                    "tool/call",
                    {
                        "callId": "c1",
                        "name": "bash",
                        "arguments": '{"command":"rm -rf /tmp/x"}',
                    },
                ),
                {
                    "inbound": "approval/request",
                    "params": {"callId": "c1", "toolName": "bash", "reason": "shell access"},
                },
                _event(
                    "tool/result",
                    {
                        "message": {
                            "toolCallId": "c1",
                            "isError": not approved,
                            "content": "ok"
                            if approved
                            else "[Blocked by harness approval policy]",
                        },
                        **({} if approved else {"error": {"blocked": True, "reason": "policy"}}),
                    },
                ),
                _assistant(text="done"),
                _TURN_END,
            ]
        )
        executor = _executor(peer)
        seen_policy: list[tuple[str, dict[str, Any]]] = []
        seen_card: list[tuple[str, dict[str, Any]]] = []

        async def elicitation(
            tool_name: str,
            payload: dict[str, Any],
            decision: bool = approved,
            sink: list[tuple[str, dict[str, Any]]] = seen_card,
        ) -> bool:
            sink.append((tool_name, payload))
            return decision

        executor._policy_evaluator = _real_policy_evaluator("ASK", seen=seen_policy)  # type: ignore[attr-defined]
        executor._elicitation_handler = elicitation  # type: ignore[assignment]
        events = _run(_collect(executor))

        assert seen_policy == [
            ("PHASE_TOOL_CALL", {"name": "bash", "arguments": {"command": "rm -rf /tmp/x"}})
        ]
        assert seen_card == [
            ("bash", {"command": "rm -rf /tmp/x", "call_id": "c1", "reason": "shell access"})
        ]
        assert peer.answers[0]["result"] == {"outcome": expected_outcome}
        completion = next(event for event in events if isinstance(event, ToolCallComplete))
        assert completion.status is (
            ToolCallStatus.SUCCESS if approved else ToolCallStatus.BLOCKED
        )
        assert executor._observed_tool_args == {}


def test_approval_fails_closed_without_a_way_to_ask() -> None:
    for use_ask_policy in (False, True):
        peer = _ScriptedPeer(
            events=[
                _event(
                    "tool/call",
                    {"callId": "c1", "name": "bash", "arguments": '{"command":"ls"}'},
                ),
                {"inbound": "approval/request", "params": {"callId": "c1", "toolName": "bash"}},
                _assistant(text="done"),
                _TURN_END,
            ]
        )
        executor = _executor(peer)
        if use_ask_policy:
            executor._policy_evaluator = _real_policy_evaluator("ASK")  # type: ignore[attr-defined]
        _run(_collect(executor))
        assert peer.answers[0]["result"] == {"outcome": "rejected"}
        assert executor._observed_tool_args == {}


def _adapter_question_handler(elicit_result: Any) -> Any:
    """Wire the real ``ExecutorAdapter._stable_ask_question_handler`` with fake elicitation."""
    from types import SimpleNamespace

    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: None, harness_label="DeepSeek")  # type: ignore[arg-type,return-value]

    async def fake_elicit(_eid: str, _params: dict[str, Any]) -> Any:
        return elicit_result

    adapter._current_ctx = SimpleNamespace(elicit=fake_elicit)  # type: ignore[assignment]
    return adapter._stable_ask_question_handler


def test_user_questions_are_answered_once_per_question_id() -> None:
    from types import SimpleNamespace

    questions = [
        {
            "id": "q1",
            "question": "Which branch?",
            "options": [{"label": "main"}, {"label": "dev"}],
        },
        {"id": "q2", "question": "Proceed?", "options": [{"label": "yes"}, {"label": "no"}]},
    ]
    peer = _ScriptedPeer(
        events=[_assistant(text="done"), _TURN_END],
        inbound=[
            {"method": "user-question/ask", "params": {"requestId": "r1", "questions": questions}},
            {"method": "user-question/ask", "params": {"requestId": "r1", "questions": questions}},
        ],
    )
    executor = _executor(peer)
    # Real ExecutorAdapter returns {**tool_input, "answers": {question_text: selection}}.
    executor._ask_question_handler = _adapter_question_handler(
        SimpleNamespace(action="accept", content={"Which branch?": "main"})
    )
    _run(_collect(executor))
    answered = peer.answers[0]["result"]["answers"]
    # Every question id appears once; duplicate inbound requestId is refused.
    assert [entry["id"] for entry in answered] == ["q1", "q2"]
    assert answered[0]["selected"] == ["main"]
    assert answered[1]["selected"] == []
    assert peer.answers[1]["error"]["code"] == -32602


def test_a_dismissed_question_card_cancels() -> None:
    from types import SimpleNamespace

    peer = _ScriptedPeer(
        events=[_assistant(text="done"), _TURN_END],
        inbound=[
            {
                "method": "user-question/ask",
                "params": {
                    "requestId": "r1",
                    "questions": [
                        {"id": "q1", "question": "Proceed?", "options": [{"label": "yes"}]}
                    ],
                },
            }
        ],
    )
    executor = _executor(peer)
    # Real ExecutorAdapter returns a plain dismissal string on decline/cancel.
    executor._ask_question_handler = _adapter_question_handler(
        SimpleNamespace(action="decline", content=None)
    )
    _run(_collect(executor))
    assert peer.answers[0]["result"] == {"cancelled": True}


# ── session lifecycle ───────────────────────────────────────────────────────


def test_a_declined_resume_rebuilds_the_conversation_cold() -> None:
    """Process replacement after multiple turns resets wire sequence watermarks."""
    for resume_ok, expected_reply in ((True, "warm ok"), (False, "cold ok")):
        first_peer = _ScriptedPeer(
            events=[_assistant(text="step a"), _assistant(text="step b"), _TURN_END]
        )
        replacement_peer = _ScriptedPeer(
            events=[_assistant(text=expected_reply), _TURN_END],
            resume_ok=resume_ok,
        )
        executor = _executor(first_peer)

        async def scenario(
            ex: DeepSeekExecutor = executor,
            p1: _ScriptedPeer = first_peer,
            p2: _ScriptedPeer = replacement_peer,
        ) -> list[Any]:
            history: list[dict[str, Any]] = []
            for turn_idx in range(3):
                history.append({"role": "user", "content": f"q{turn_idx}", "session_id": "s1"})
                out = await asyncio.wait_for(
                    _collect(ex, messages=list(history)),
                    timeout=2.0,
                )
                assert isinstance(out[-1], TurnComplete)
                history.append(
                    {"role": "assistant", "content": "step a\nstep b", "session_id": "s1"}
                )
            assert ex._session_states["s1"].rpc is not None
            assert ex._session_states["s1"].rpc.last_prompt_ack_seq >= 9
            assert p1.terminated is False

            # Changing reasoning_effort replaces the RPC subprocess, whose _rx_seq restarts at 0.
            _PEER["peer"] = p2
            history.append({"role": "user", "content": "after swap", "session_id": "s1"})
            return await asyncio.wait_for(
                _collect(
                    ex,
                    messages=history,
                    config=ExecutorConfig(extra={"reasoning_effort": "high"}),
                ),
                timeout=2.0,
            )

        events = _run(scenario())
        assert first_peer.terminated is True
        prompt = next(r for r in replacement_peer.requests if r["method"] == "session/prompt")
        prompt_text = prompt["params"]["contentBlocks"][0]["text"]
        if resume_ok:
            assert prompt_text == "after swap"
        else:
            assert (
                "Conversation so far" in prompt_text
                and "q0" in prompt_text
                and "after swap" in prompt_text
            )
        assert "".join(e.text for e in events if isinstance(e, TextChunk)) == expected_reply
        assert isinstance(events[-1], TurnComplete)


@pytest.mark.parametrize("teardown", ["interrupt", "close"])
def test_teardown_while_rotating_does_not_respawn(teardown: str) -> None:
    """A session interrupted or closed while its old process shuts down is not respawned."""
    old_peer = _ScriptedPeer(events=[_assistant(text="one"), _TURN_END], answer_shutdown=False)
    new_peer = _ScriptedPeer(events=[_assistant(text="respawned"), _TURN_END])
    executor = _executor(old_peer)

    async def scenario() -> list[Any]:
        assert isinstance((await _collect(executor))[-1], TurnComplete)
        _PEER["peer"] = new_peer
        turn = asyncio.create_task(
            _collect(executor, config=ExecutorConfig(extra={"reasoning_effort": "high"}))
        )
        await poll_until_async(lambda: any(r["method"] == "shutdown" for r in old_peer.requests))
        if teardown == "interrupt":
            assert await executor.interrupt_session("s1") is True
        else:
            await executor.close_session("s1")
        return await asyncio.wait_for(turn, timeout=5.0)

    events = _run(scenario())
    assert [type(event) for event in events] == [ExecutorError]
    assert new_peer.argv == []


@pytest.mark.posix_only
@pytest.mark.parametrize("teardown", ["cancel", "interrupt", "close"])
def test_teardown_during_initialize_terminates_spawned_child(
    teardown: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancel, interrupt, or close while ``initialize`` is held reaps the child and scratch dir."""
    monkeypatch.setattr(
        deepseek_executor, "_create_subprocess_exec", asyncio.create_subprocess_exec
    )
    scratch_root = tmp_path / "scratch"
    scratch_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch_root))
    pid_file = tmp_path / "held_dsh.pid"
    fake_dsh = tmp_path / "held_dsh.py"
    # The pid file appears only after the initialize request is read, proving the hold.
    fake_dsh.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, sys, time\n"
        "sys.stdin.readline()\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    fake_dsh.chmod(0o755)
    executor = DeepSeekExecutor(
        dsh_path=str(fake_dsh),
        cwd=str(tmp_path),
        env={"PATH": os.environ.get("PATH", "/usr/bin"), "HOME": str(tmp_path)},
        omnigent_mcp=False,
    )

    async def scenario() -> tuple[int, list[Any]]:
        events: list[Any] = []

        async def consume() -> None:
            async for event in executor.run_turn(
                [{"role": "user", "content": "hi", "session_id": "s_cancel"}],
                [],
                "prompt",
                None,
            ):
                events.append(event)

        task = asyncio.create_task(consume())
        await poll_until_async(
            lambda: pid_file.exists() and pid_file.read_text(encoding="utf-8").strip()
        )
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        if teardown == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5.0)
        else:
            if teardown == "interrupt":
                assert await executor.interrupt_session("s_cancel") is True
            else:
                await executor.close_session("s_cancel")
            await asyncio.wait_for(task, timeout=5.0)
        return child_pid, events

    child_pid, events = _run(scenario())
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)
    assert list(scratch_root.iterdir()) == []
    if teardown != "cancel":
        assert [type(event) for event in events] == [ExecutorError]


def test_a_followup_reaches_the_live_session() -> None:
    """Follow-ups steer active turns across pre-ack idle, reject post-idle, and isolate Turn 2."""
    peer = _ScriptedPeer(events=[_assistant(text="working")], go_idle=False)
    executor = _executor(peer)

    async def scenario() -> tuple[bool, bool, bool, list[Any], list[Any]]:
        turn1_events: list[Any] = []
        working_seen = asyncio.Event()
        steered_seen = asyncio.Event()

        async def consume_turn1() -> None:
            async for event in executor.run_turn(
                [{"role": "user", "content": "start", "session_id": "s1"}],
                [],
                "You are a test agent.",
                None,
            ):
                turn1_events.append(event)
                if isinstance(event, TextChunk) and event.text == "working":
                    working_seen.set()
                elif isinstance(event, TextChunk) and event.text == "steered ok":
                    steered_seen.set()

        task = asyncio.create_task(consume_turn1())
        await asyncio.wait_for(working_seen.wait(), timeout=2.0)

        # 1. Normal mid-turn follow-up before any idle frame.
        peer._events = [_assistant(text="steered ok")]
        peer._go_idle = False
        enqueued_mid = await executor.enqueue_session_message("s1", "also check the lint")
        await asyncio.wait_for(steered_seen.wait(), timeout=2.0)

        # 2. Boundary follow-up: peer emits an idle frame right before acknowledging
        #    the accepted follow-up prompt; Turn 1 must keep streaming until the
        #    follow-up's own terminal idle arrives.
        peer._events = [_assistant(text="boundary ok"), _TURN_END]
        peer._go_idle = True
        peer.emit_idle_before_prompt_ack = True
        enqueued_boundary = await executor.enqueue_session_message("s1", "before final idle")
        await asyncio.wait_for(task, timeout=2.0)

        # 3. Once Turn 1 has committed its final idle, enqueue refuses new messages
        #    so ExecutorAdapter holds them for the next explicit run_turn call.
        enqueued_after_idle = await executor.enqueue_session_message("s1", "after idle")

        # 4. Subsequent Turn 2 gets only its own prompt and outputs.
        peer._events = [_assistant(text="turn two reply"), _TURN_END]
        peer._go_idle = True
        turn2_events = await _collect(
            executor,
            messages=[
                {"role": "user", "content": "start", "session_id": "s1"},
                {"role": "assistant", "content": "boundary ok", "session_id": "s1"},
                {"role": "user", "content": "second turn prompt", "session_id": "s1"},
            ],
        )
        return enqueued_mid, enqueued_boundary, enqueued_after_idle, turn1_events, turn2_events

    enq_mid, enq_boundary, enq_after_idle, turn1_events, turn2_events = _run(scenario())
    assert (enq_mid, enq_boundary, enq_after_idle) == (True, True, False)
    prompts = [r for r in peer.requests if r["method"] == "session/prompt"]
    assert [p["params"]["contentBlocks"][0]["text"] for p in prompts] == [
        "start",
        "also check the lint",
        "before final idle",
        "second turn prompt",
    ]
    assert [e.text for e in turn1_events if isinstance(e, TextChunk)] == [
        "working",
        "steered ok",
        "boundary ok",
    ]
    assert isinstance(turn1_events[-1], TurnComplete)
    assert [e.text for e in turn2_events if isinstance(e, TextChunk)] == ["turn two reply"]
    assert isinstance(turn2_events[-1], TurnComplete)


def test_followup_translates_inline_images_and_rejects_remote_urls() -> None:
    """Real ExecutorAdapter injections preserve multimodal blocks and refuse remote URLs."""
    from omnigent.inner.native_attachments import framework_text_notice_block
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import CreateResponseRequest, InjectionConsumedEvent

    peer = _ScriptedPeer(events=[_assistant(text="ok")], go_idle=False)
    executor = _executor(peer)
    assert executor.preserves_message_content_blocks() is True
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="s1")

    class _QueueCtx:
        def __init__(self, items: list[CreateResponseRequest]) -> None:
            self._items = list(items)
            self.emitted: list[Any] = []
            self.response_id = "resp_ds"
            self.session_id = "sess_ds"
            self.cancelled = asyncio.Event()

        async def next_injection(self, timeout: float | None = None) -> Any:
            del timeout
            if not self._items:
                return None
            return self._items.pop(0)

        def emit(self, event: Any) -> None:
            self.emitted.append(event)

    async def scenario() -> tuple[list[Any], list[Any]]:
        turn_started = asyncio.Event()
        turn_events: list[Any] = []

        async def consume() -> None:
            async for event in executor.run_turn(
                [{"role": "user", "content": "hi", "session_id": "s1"}],
                [],
                "You are a test agent.",
                None,
            ):
                turn_events.append(event)
                if isinstance(event, TextChunk):
                    turn_started.set()

        task = asyncio.create_task(consume())
        await asyncio.wait_for(turn_started.wait(), timeout=2.0)

        ctx = _QueueCtx(
            [
                CreateResponseRequest(
                    model="m",
                    injection_id="inj_text_img",
                    input=[
                        {
                            "type": "message",
                            "role": "user",
                            "content": [
                                framework_text_notice_block("Sender: alice"),
                                {"type": "input_text", "text": "look at this"},
                                {
                                    "type": "input_image",
                                    "image_url": "data:image/png;base64,iVBORw0KGgo=",
                                },
                            ],
                        }
                    ],
                ),
                CreateResponseRequest(
                    model="m",
                    injection_id="inj_img_only",
                    input=[
                        {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_image",
                                    "image_url": "data:image/png;base64,AAAA",
                                }
                            ],
                        }
                    ],
                ),
                CreateResponseRequest(
                    model="m",
                    injection_id="inj_bad_url",
                    input=[
                        {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_image",
                                    "image_url": "https://example.com/pic.png",
                                }
                            ],
                        }
                    ],
                ),
            ]
        )
        # Keep the turn active across both accepted follow-ups, then push terminal idle.
        peer._events = []
        peer._go_idle = False
        await adapter._watch_injections(ctx, executor)  # type: ignore[arg-type]
        assert peer._session_id is not None
        peer.stdout.push(
            {
                "jsonrpc": "2.0",
                "method": "session.status",
                "params": {"sessionId": peer._session_id, "status": "idle"},
            }
        )
        await asyncio.wait_for(task, timeout=2.0)

        remote_turn = await _collect(
            executor,
            messages=[
                {
                    "role": "user",
                    "session_id": "s1",
                    "content": [
                        {"type": "input_image", "image_url": "https://example.com/remote.png"}
                    ],
                }
            ],
        )
        return ctx.emitted, remote_turn

    emitted, remote_turn = _run(scenario())
    consumed_ids = [e.injection_id for e in emitted if isinstance(e, InjectionConsumedEvent)]
    # Both inline-image injections were consumed; the remote URL injection was refused.
    assert consumed_ids == ["inj_text_img", "inj_img_only"]
    assert isinstance(remote_turn[-1], ExecutorError)
    assert "inline image bytes" in remote_turn[-1].message

    prompts = [r for r in peer.requests if r["method"] == "session/prompt"]
    assert len(prompts) == 3  # initial turn + 2 accepted injections
    first_inj_blocks = prompts[1]["params"]["contentBlocks"]
    assert first_inj_blocks == [
        {"type": "text", "text": "Sender: alice\n\nlook at this"},
        {"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"},
    ]
    second_inj_blocks = prompts[2]["params"]["contentBlocks"]
    assert second_inj_blocks == [{"type": "image", "data": "AAAA", "mimeType": "image/png"}]


def test_interrupt_drops_the_session_because_the_wire_cannot_cancel() -> None:
    """Interrupting mid-turn wakes the waiting stream immediately and rebuilds cleanly."""
    first_peer = _ScriptedPeer(events=[_assistant(text="partial")], go_idle=False)
    second_peer = _ScriptedPeer(events=[_assistant(text="recovered"), _TURN_END])
    executor = _executor(first_peer)

    async def scenario() -> tuple[list[Any], bool, bool, list[Any]]:
        stream_events: list[Any] = []
        turn_started = asyncio.Event()

        async def consume() -> None:
            async for event in executor.run_turn(
                [{"role": "user", "content": "hi", "session_id": "s1"}], [], "prompt", None
            ):
                stream_events.append(event)
                if isinstance(event, TextChunk):
                    turn_started.set()

        task = asyncio.create_task(consume())
        await asyncio.wait_for(turn_started.wait(), timeout=2.0)
        first = await executor.interrupt_session("s1")
        second = await executor.interrupt_session("s1")
        # Transport closure must wake _stream_turn promptly rather than hanging.
        await asyncio.wait_for(task, timeout=2.0)

        _PEER["peer"] = second_peer
        next_events = await _collect(
            executor,
            messages=[
                {"role": "user", "content": "hi", "session_id": "s1"},
                {"role": "assistant", "content": "partial", "session_id": "s1"},
                {"role": "user", "content": "continue", "session_id": "s1"},
            ],
        )
        return stream_events, first, second, next_events

    stream_events, first, second, next_events = _run(scenario())
    assert first is True
    # Idempotent: a second request on an already-interrupted session is a no-op.
    assert second is True
    assert first_peer.terminated is True
    assert isinstance(stream_events[-1], ExecutorError)
    assert stream_events[-1].preserve_session is True
    assert any(isinstance(e, TextChunk) and e.text == "recovered" for e in next_events)
    assert isinstance(next_events[-1], TurnComplete)


def test_sandbox_policy_fails_closed_before_spawning_dsh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.inner import deepseek_harness
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.inner.sandbox import UnsupportedHarnessSandboxError
    from omnigent.runtime.workflow import _serialize_os_env

    bwrap_spec = OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap", write_paths=["."]))
    with pytest.raises(UnsupportedHarnessSandboxError, match="DeepSeek cannot enforce"):
        DeepSeekExecutor(dsh_path="/fake/dsh", cwd="/tmp", omnigent_mcp=False, os_env=bwrap_spec)

    payload = _serialize_os_env(bwrap_spec)
    assert payload is not None
    monkeypatch.setenv(deepseek_harness._ENV_OS_ENV, payload)
    with pytest.raises(UnsupportedHarnessSandboxError, match="DeepSeek cannot enforce"):
        deepseek_harness._build_deepseek_executor()

    none_payload = _serialize_os_env(OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")))
    assert none_payload is not None
    monkeypatch.setenv(deepseek_harness._ENV_OS_ENV, none_payload)
    built = deepseek_harness._build_deepseek_executor()
    assert isinstance(built, DeepSeekExecutor)


def test_the_overlay_handed_to_dsh_is_loadable_yaml(tmp_path: Path) -> None:
    ambient_home = tmp_path / "ambient-dsh"
    ambient_home.mkdir()
    (ambient_home / "credentials.json").write_text('{"token":"t"}', encoding="utf-8")
    peer = _ScriptedPeer(events=[_assistant(text="ok"), _TURN_END])
    executor = DeepSeekExecutor(
        dsh_path="/fake/dsh",
        cwd=str(tmp_path),
        env={"PATH": "/usr/bin", "DSH_HOME": str(ambient_home)},
        omnigent_mcp=False,
    )
    _PEER["peer"] = peer
    _run(_collect(executor))

    assert peer.argv[1:3] == ["--profile", "sdk"]
    assert peer.argv[3] == "--patch"
    overlay_path = Path(peer.argv[4])
    entries = yaml.safe_load(overlay_path.read_text(encoding="utf-8"))
    ids = [entry.get("id") for entry in entries]
    assert "agent-default-model" in ids
    assert {"id": "tool-plugin-manager", "disabled": True} in entries
    # Session-private DSH_HOME must win over an ambient DSH_HOME while linking its creds.
    assert peer.env["DSH_HOME"] != str(ambient_home)
    assert peer.env["DSH_HOME"].endswith("dsh-home")
    assert (Path(peer.env["DSH_HOME"]) / "credentials.json").is_symlink()
    _run(executor.close())
