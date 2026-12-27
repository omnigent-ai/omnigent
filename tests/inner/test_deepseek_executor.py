"""DeepSeek Harness executor against a scripted ``dsh --profile sdk`` peer.

The peer here answers the real wire: newline-delimited JSON-RPC 2.0, the eight
client methods, the six notifications, and both inbound decision requests. It
never spawns a process, so the whole protocol surface is exercised in-process.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from omnigent.inner import deepseek_executor
from omnigent.inner.deepseek_executor import (
    DeepSeekExecutor,
    DeepSeekRoute,
    _DeepSeekSessionState,
    _effort_for_dsh,
    _split_prompt_content,
    _usage_from_dsh,
    build_prompt,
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
        self._session_id: str | None = None
        self._buffer = bytearray()
        self._next_inbound_id = 0
        self.on_prompt: Any = None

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
            scratch = getattr(state.rpc, "_tmp_dir", None)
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


def test_overlay_for_the_official_provider_has_no_route_row() -> None:
    entries = build_session_overlay(route=DeepSeekRoute(), instructions=None)
    ids = [entry.get("id") for entry in entries]
    assert "agent-default-model" in ids
    assert "compaction-basic" not in ids
    assert not any("insert" in entry for entry in entries)


def test_overlay_mounts_a_gateway_route_with_compaction_and_mcp() -> None:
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


def test_gateway_overlay_declares_reasoning_efforts_only_when_requested() -> None:
    route = resolve_route(
        model="qwen3.8-27b",
        base_url="http://127.0.0.1:18001/v1",
        api_key="k",
    )
    entries = build_session_overlay(route=route, instructions=None, reasoning=True)
    provider_row = entries[0]["insert"][0]
    efforts = provider_row["config"]["models"][0]["reasoningEfforts"]
    assert efforts["off"] == "none"
    assert efforts["medium"] == "medium"
    assert efforts["xhigh"] == "xhigh"


def test_effort_maps_onto_the_dsh_vocabulary() -> None:
    assert _effort_for_dsh(None) is None
    assert _effort_for_dsh("default") is None
    assert _effort_for_dsh("low") == "low"
    # dsh-official has no medium rung, and ties resolve downward.
    assert _effort_for_dsh("medium") == "low"
    assert _effort_for_dsh("high") == "high"
    assert _effort_for_dsh("xhigh") == "max"
    # A mounted gateway route preserves the full OpenAI ladder.
    assert _effort_for_dsh("none", gateway=True) == "off"
    assert _effort_for_dsh("minimal", gateway=True) == "minimal"
    assert _effort_for_dsh("medium", gateway=True) == "medium"
    assert _effort_for_dsh("xhigh", gateway=True) == "xhigh"
    with pytest.raises(ValueError):
        _effort_for_dsh("turbo")


def test_usage_counts_are_disjoint_in_the_harness_report() -> None:
    usage = _usage_from_dsh(
        {"inputTokens": 100, "outputTokens": 20, "cacheReadTokens": 5, "cacheWriteTokens": 2}
    )
    assert usage == {
        "input_tokens": 107,
        "output_tokens": 20,
        "total_tokens": 127,
        "cache_read_input_tokens": 5,
        "cache_creation_input_tokens": 2,
    }
    assert _usage_from_dsh(None) is None
    assert _usage_from_dsh({"inputTokens": 0}) is None


def test_prompt_blocks_carry_inline_images_natively() -> None:
    blocks = _split_prompt_content(
        [
            {"type": "input_text", "text": "look"},
            {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
        ]
    )
    assert blocks[0] == {"type": "text", "text": "look"}
    assert blocks[1] == {"type": "image", "data": "AAAA", "mimeType": "image/png"}


def test_prompt_blocks_reject_a_remote_image_url() -> None:
    with pytest.raises(ValueError, match="inline image bytes"):
        _split_prompt_content([{"type": "input_image", "image_url": "https://example.com/a.png"}])


def test_cold_rebuild_prefixes_the_transcript() -> None:
    messages = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": "second"},
    ]
    cold = build_prompt(messages, is_first_turn=True)
    assert isinstance(cold, str)
    assert "Conversation so far" in cold and "second" in cold
    warm = build_prompt(messages, is_first_turn=False)
    assert warm == "second"


def test_a_broken_gateway_url_is_rejected_before_the_executor_is_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One provider's bad URL must not take down the whole setup menu."""
    from omnigent.errors import OmnigentError
    from omnigent.inner import deepseek_harness

    monkeypatch.setenv("HARNESS_DEEPSEEK_BASE_URL", "https://[")
    with pytest.raises(OmnigentError):
        deepseek_harness._build_deepseek_executor()
    # The port is what rejects this one, and it raises later than the parse.
    monkeypatch.setenv("HARNESS_DEEPSEEK_BASE_URL", "https://host:port/v1")
    with pytest.raises(OmnigentError):
        deepseek_harness._build_deepseek_executor()


def test_a_sound_gateway_url_selects_the_mounted_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.inner import deepseek_harness

    monkeypatch.setenv("HARNESS_DEEPSEEK_BASE_URL", "http://127.0.0.1:18001/v1/")
    monkeypatch.setenv("HARNESS_DEEPSEEK_MODEL", "qwen3.8-27b")
    executor = deepseek_harness._build_deepseek_executor()
    route = executor._route  # type: ignore[attr-defined]
    assert route is not None
    # The trailing slash is trimmed, and the route is the mounted one.
    assert route.base_url == "http://127.0.0.1:18001/v1"
    assert route.mounts_provider is True
    assert route.model == "qwen3.8-27b"


# ── the turn, end to end against the peer ───────────────────────────────────


def test_handshake_declares_both_inbound_capabilities() -> None:
    peer = _ScriptedPeer(events=[_assistant(text="hello"), _TURN_END])
    executor = _executor(peer)
    events = _run(_collect(executor))

    initialize = next(r for r in peer.requests if r["method"] == "initialize")
    params = initialize["params"]
    assert params["provider"] == "deepseek-official"
    assert params["model"] == "deepseek-flash"
    assert params["approvalRequests"] is True
    assert params["capabilities"] == {"userQuestions": True}
    assert params["cwd"] == "/tmp"
    assert isinstance(events[-1], TurnComplete)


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
            _assistant(text="step one", usage={"inputTokens": 10, "outputTokens": 2}),
            _assistant(text="step two", usage={"inputTokens": 20, "outputTokens": 5}),
            _TURN_END,
        ]
    )
    events = _run(_collect(_executor(peer)))
    complete = events[-1]
    assert isinstance(complete, TurnComplete)
    assert complete.usage is not None
    assert complete.usage["input_tokens"] == 30
    assert complete.usage["output_tokens"] == 7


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
            _assistant(text="done"),
            _TURN_END,
        ]
    )
    tools = [{"name": "web_search", "description": "", "parameters": {}}]
    events = _run(_collect(_executor(peer), tools=tools))

    request = next(event for event in events if isinstance(event, ToolCallRequest))
    assert request.name == "web_search"
    assert request.args == {"query": "omnigent"}
    assert request.metadata["call_id"] == "call-1"
    # The bridged tool round-trips through Omnigent's dispatch, so the card is
    # not marked as having run inside the vendor CLI.
    assert request.metadata["internally_executed"] is False
    completion = next(event for event in events if isinstance(event, ToolCallComplete))
    assert completion.metadata["call_id"] == "call-1"
    assert completion.status is ToolCallStatus.SUCCESS


def test_a_vendor_owned_tool_is_marked_internally_executed() -> None:
    peer = _ScriptedPeer(
        events=[
            _event(
                "tool/call",
                {"turn": 0, "step": 0, "callId": "c", "name": "bash", "arguments": "{}"},
            ),
            _TURN_END,
        ]
    )
    events = _run(_collect(_executor(peer)))
    request = next(event for event in events if isinstance(event, ToolCallRequest))
    assert request.metadata["internally_executed"] is True


def test_a_policy_blocked_result_is_reported_as_blocked() -> None:
    peer = _ScriptedPeer(
        events=[
            _event(
                "tool/call",
                {"turn": 0, "step": 0, "callId": "c", "name": "bash", "arguments": "{}"},
            ),
            _event(
                "tool/result",
                {
                    "turn": 0,
                    "step": 0,
                    "message": {"role": "tool", "toolCallId": "c", "isError": True},
                    "error": {"blocked": True, "reason": "policy"},
                },
            ),
            _TURN_END,
        ]
    )
    events = _run(_collect(_executor(peer)))
    completion = next(event for event in events if isinstance(event, ToolCallComplete))
    assert completion.status is ToolCallStatus.BLOCKED


def test_compaction_bracket_becomes_start_and_complete() -> None:
    peer = _ScriptedPeer(
        events=[
            _event("compaction/start", {"compactionId": "c1", "turn": 0}),
            _event(
                "compaction/summary",
                {
                    "compactionId": "c1",
                    "summary": [{"type": "text", "text": "we discussed tests"}],
                    "shadowedTokenCount": 4096,
                },
            ),
            _event("compaction/end", {"compactionId": "c1", "turn": 0}),
            _assistant(text="carrying on"),
            _TURN_END,
        ]
    )
    events = _run(_collect(_executor(peer)))
    assert any(isinstance(event, CompactionStarted) for event in events)
    complete = next(event for event in events if isinstance(event, CompactionComplete))
    assert complete.summary == "we discussed tests"
    assert complete.token_count == 4096


def test_a_failed_compaction_keeps_the_turn_going_without_a_summary() -> None:
    peer = _ScriptedPeer(
        events=[
            _event("compaction/start", {"compactionId": "c1", "turn": 0}),
            _event("compaction/end", {"compactionId": "c1", "turn": 0, "error": "overflow"}),
            _assistant(text="still here"),
            _TURN_END,
        ]
    )
    events = _run(_collect(_executor(peer)))
    assert not any(isinstance(event, CompactionComplete) for event in events)
    assert isinstance(events[-1], TurnComplete)


def test_subagent_notifications_surface_as_child_rows() -> None:
    peer = _ScriptedPeer(
        events=[
            {"notification": "subagent.started", "params": {"childSessionId": "child-1"}},
            {
                "notification": "subagent.finished",
                "params": {
                    "childSessionId": "child-1",
                    "agentId": "reviewer",
                    "status": "ok",
                    "lastAssistantMessage": [{"type": "text", "text": "reviewed"}],
                },
            },
            _assistant(text="done"),
            _TURN_END,
        ]
    )
    events = _run(_collect(_executor(peer)))
    started = next(event for event in events if isinstance(event, SubAgentStarted))
    finished = next(event for event in events if isinstance(event, SubAgentCompleted))
    assert started.child_key == "child-1"
    assert finished.child_key == "child-1"
    assert finished.ok is True
    assert finished.summary == "reviewed"


def test_a_child_session_going_idle_does_not_end_the_turn() -> None:
    """``session.status`` reports every session in the runtime, children too."""
    peer = _ScriptedPeer(
        events=[
            {"notification": "subagent.started", "params": {"childSessionId": "child-1"}},
            {"status_for": "child-1"},
            _assistant(text="after the child finished"),
            _TURN_END,
        ]
    )
    events = _run(_collect(_executor(peer)))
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
    """Once session/prompt is written (before or after ack), EOF is ambiguous, not undelivered."""
    for answer_prompt in (False, True):
        peer = _ScriptedPeer(events=[], answer_prompt=answer_prompt, go_idle=False)
        executor = _executor(peer)

        async def drain(agen: Any, sink: list[Any]) -> None:
            async for event in agen:
                sink.append(event)

        async def scenario(ex: DeepSeekExecutor = executor, p: _ScriptedPeer = peer) -> list[Any]:
            events: list[Any] = []
            prompt_seen = asyncio.Event()
            p.on_prompt = prompt_seen.set
            agen = ex.run_turn(
                [{"role": "user", "content": "hi", "session_id": "s1"}], [], "prompt", None
            )
            task = asyncio.create_task(drain(agen, events))
            await asyncio.wait_for(prompt_seen.wait(), timeout=2.0)
            p.stdout.eof()
            await task
            return events

        events = _run(scenario())
        error = events[-1]
        assert isinstance(error, ExecutorError)
        assert error.undelivered is False
        assert error.retryable is True


def test_eof_mid_turn_after_output_is_not_replay_safe() -> None:
    """Once the harness streamed a step, a retry could duplicate the work."""
    peer = _ScriptedPeer(events=[_assistant(text="partial")], go_idle=False)
    executor = _executor(peer)

    async def drain(agen: Any, sink: list[Any]) -> None:
        async for event in agen:
            sink.append(event)

    async def scenario() -> list[Any]:
        events: list[Any] = []
        agen = executor.run_turn(
            [{"role": "user", "content": "hi", "session_id": "s1"}], [], "prompt", None
        )
        task = asyncio.create_task(drain(agen, events))
        await asyncio.sleep(0.05)
        peer.stdout.eof()
        await task
        return events

    events = _run(scenario())
    error = events[-1]
    assert isinstance(error, ExecutorError)
    assert error.undelivered is False
    assert any(isinstance(event, TextChunk) for event in events)


# ── policies, elicitation and questions ─────────────────────────────────────


def test_approval_is_allowed_once_when_the_user_approves() -> None:
    peer = _ScriptedPeer(
        events=[_assistant(text="done"), _TURN_END],
        inbound=[{"method": "approval/request", "params": {"toolName": "bash", "callId": "c"}}],
    )
    executor = _executor(peer)
    asked: list[str] = []

    async def elicitation(tool_name: str, _payload: dict[str, Any]) -> bool:
        asked.append(tool_name)
        return True

    executor._elicitation_handler = elicitation  # type: ignore[assignment]
    _run(_collect(executor))
    assert asked == ["bash"]
    assert peer.answers[0]["result"] == {"outcome": "allowed-once"}


def test_approval_is_rejected_when_the_user_declines() -> None:
    peer = _ScriptedPeer(
        events=[_assistant(text="done"), _TURN_END],
        inbound=[{"method": "approval/request", "params": {"toolName": "bash"}}],
    )
    executor = _executor(peer)

    async def elicitation(_tool_name: str, _payload: dict[str, Any]) -> bool:
        return False

    executor._elicitation_handler = elicitation  # type: ignore[assignment]
    _run(_collect(executor))
    assert peer.answers[0]["result"] == {"outcome": "rejected"}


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
                {"message": {"toolCallId": "c1", "isError": False, "content": "ok"}},
            ),
            _assistant(text="done"),
            _TURN_END,
        ]
    )
    executor = _executor(peer)
    seen_policy: list[tuple[str, dict[str, Any]]] = []
    seen_card: list[tuple[str, dict[str, Any]]] = []

    async def elicitation(tool_name: str, payload: dict[str, Any]) -> bool:
        seen_card.append((tool_name, payload))
        return True

    executor._policy_evaluator = _real_policy_evaluator("ASK", seen=seen_policy)  # type: ignore[attr-defined]
    executor._elicitation_handler = elicitation  # type: ignore[assignment]
    _run(_collect(executor))

    assert seen_policy == [
        ("PHASE_TOOL_CALL", {"name": "bash", "arguments": {"command": "rm -rf /tmp/x"}})
    ]
    assert seen_card == [
        ("bash", {"command": "rm -rf /tmp/x", "call_id": "c1", "reason": "shell access"})
    ]
    assert peer.answers[0]["result"] == {"outcome": "allowed-once"}
    assert executor._observed_tool_args == {}


def test_policy_ask_without_elicitation_handler_rejects_immediately() -> None:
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
    executor._policy_evaluator = _real_policy_evaluator("ASK")  # type: ignore[attr-defined]
    _run(_collect(executor))

    assert peer.answers[0]["result"] == {"outcome": "rejected"}
    assert executor._observed_tool_args == {}


def test_approval_fails_closed_without_a_way_to_ask() -> None:
    peer = _ScriptedPeer(
        events=[_assistant(text="done"), _TURN_END],
        inbound=[{"method": "approval/request", "params": {"toolName": "bash"}}],
    )
    _run(_collect(_executor(peer)))
    # Only allowed-once permits the operation, so an unanswerable ask is a no.
    assert peer.answers[0]["result"] == {"outcome": "rejected"}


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
            {"method": "user-question/ask", "params": {"requestId": "r1", "questions": questions}}
        ],
    )
    executor = _executor(peer)
    # Real ExecutorAdapter returns {**tool_input, "answers": {question_text: selection}}.
    executor._ask_question_handler = _adapter_question_handler(
        SimpleNamespace(action="accept", content={"Which branch?": "main"})
    )
    _run(_collect(executor))
    answered = peer.answers[0]["result"]["answers"]
    # Every id exactly once, translated from question text back to question id.
    assert [entry["id"] for entry in answered] == ["q1", "q2"]
    assert answered[0]["selected"] == ["main"]
    assert answered[1]["selected"] == []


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


def test_a_repeated_request_id_is_refused() -> None:
    from types import SimpleNamespace

    q = {"id": "q1", "question": "Proceed?", "options": [{"label": "ok"}]}
    peer = _ScriptedPeer(
        events=[_assistant(text="done"), _TURN_END],
        inbound=[
            {"method": "user-question/ask", "params": {"requestId": "r1", "questions": [q]}},
            {"method": "user-question/ask", "params": {"requestId": "r1", "questions": [q]}},
        ],
    )
    executor = _executor(peer)
    executor._ask_question_handler = _adapter_question_handler(
        SimpleNamespace(action="accept", content={"Proceed?": "ok"})
    )
    _run(_collect(executor))
    assert peer.answers[0]["result"] == {"answers": [{"id": "q1", "selected": ["ok"]}]}
    assert peer.answers[1]["error"]["code"] == -32602


# ── session lifecycle ───────────────────────────────────────────────────────


def test_a_resumable_session_skips_the_transcript_replay() -> None:
    history = [
        {"role": "user", "content": "first", "session_id": "s1"},
        {"role": "assistant", "content": "answer", "session_id": "s1"},
        {"role": "user", "content": "second", "session_id": "s1"},
    ]
    peer = _ScriptedPeer(events=[_assistant(text="warm ok"), _TURN_END], resume_ok=True)
    executor = _executor(peer)
    # A stored vendor session id is what makes the next turn warm.
    executor._session_states["s1"] = _DeepSeekSessionState(dsh_session_id="stored-session")
    events = _run(_collect(executor, messages=history))
    prompt = next(r for r in peer.requests if r["method"] == "session/prompt")
    blocks = prompt["params"]["contentBlocks"]
    assert blocks[0]["text"] == "second"
    assert "".join(e.text for e in events if isinstance(e, TextChunk)) == "warm ok"
    assert isinstance(events[-1], TurnComplete)


def test_a_declined_resume_rebuilds_the_conversation_cold() -> None:
    history = [
        {"role": "user", "content": "first", "session_id": "s1"},
        {"role": "assistant", "content": "answer", "session_id": "s1"},
        {"role": "user", "content": "second", "session_id": "s1"},
    ]
    peer = _ScriptedPeer(events=[_assistant(text="cold ok"), _TURN_END], resume_ok=False)
    executor = _executor(peer)
    executor._session_states["s1"] = _DeepSeekSessionState(dsh_session_id="gone")
    events = _run(_collect(executor, messages=history))
    prompt = next(r for r in peer.requests if r["method"] == "session/prompt")
    text = prompt["params"]["contentBlocks"][0]["text"]
    assert "Conversation so far" in text and "first" in text and "second" in text
    assert "".join(e.text for e in events if isinstance(e, TextChunk)) == "cold ok"
    assert isinstance(events[-1], TurnComplete)


def test_a_followup_reaches_the_live_session() -> None:
    peer = _ScriptedPeer(events=[_assistant(text="working")], go_idle=False)
    executor = _executor(peer)

    async def scenario() -> tuple[bool, list[Any]]:
        collected: list[Any] = []
        turn_active = asyncio.Event()

        async def consume() -> None:
            async for event in executor.run_turn(
                [{"role": "user", "content": "start", "session_id": "s1"}], [], "prompt", None
            ):
                collected.append(event)
                if isinstance(event, TextChunk) and event.text == "working":
                    turn_active.set()

        task = asyncio.create_task(consume())
        await asyncio.wait_for(turn_active.wait(), timeout=2.0)
        peer._events = [_assistant(text="steered ok"), _TURN_END]
        peer._go_idle = True
        enqueued = await executor.enqueue_session_message("s1", "also check the lint")
        await asyncio.wait_for(task, timeout=2.0)
        return enqueued, collected

    enqueued, events = _run(scenario())
    assert enqueued is True
    prompts = [r for r in peer.requests if r["method"] == "session/prompt"]
    assert [p["params"]["contentBlocks"][0]["text"] for p in prompts] == [
        "start",
        "also check the lint",
    ]
    assert [e.text for e in events if isinstance(e, TextChunk)] == ["working", "steered ok"]
    assert isinstance(events[-1], TurnComplete)


def test_followup_translates_inline_images_and_rejects_remote_urls() -> None:
    """Real ExecutorAdapter injections preserve multimodal blocks and refuse remote URLs."""
    from omnigent.inner.native_attachments import framework_text_notice_block
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import CreateResponseRequest, InjectionConsumedEvent

    peer = _ScriptedPeer(events=[_assistant(text="ok"), _TURN_END])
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

    async def scenario() -> list[Any]:
        await _collect(executor)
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
        await adapter._watch_injections(ctx, executor)  # type: ignore[arg-type]
        return ctx.emitted

    emitted = _run(scenario())
    consumed_ids = [e.injection_id for e in emitted if isinstance(e, InjectionConsumedEvent)]
    # Both inline-image injections were consumed; the remote URL injection was refused.
    assert consumed_ids == ["inj_text_img", "inj_img_only"]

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


def test_reasoning_effort_reaches_the_handshake() -> None:
    peer = _ScriptedPeer(events=[_assistant(text="ok"), _TURN_END])
    config = ExecutorConfig(model=None, extra={"reasoning_effort": "high"})
    _run(_collect(_executor(peer), config=config))
    initialize = next(r for r in peer.requests if r["method"] == "initialize")
    assert initialize["params"]["reasoningEffort"] == "high"


def test_changing_reasoning_effort_rehandshakes_and_resumes_warm() -> None:
    first_peer = _ScriptedPeer(events=[_assistant(text="one"), _TURN_END])
    second_peer = _ScriptedPeer(events=[_assistant(text="two"), _TURN_END], resume_ok=True)
    route = resolve_route(
        model="omnigent-gateway-model",
        base_url="http://127.0.0.1:18001/v1",
        api_key="k",
    )
    executor = _executor(first_peer, route=route)

    async def scenario() -> None:
        await _collect(
            executor,
            messages=[{"role": "user", "content": "first", "session_id": "s1"}],
            config=ExecutorConfig(model=None, extra={"reasoning_effort": "medium"}),
        )
        _PEER["peer"] = second_peer
        await _collect(
            executor,
            messages=[
                {"role": "user", "content": "first", "session_id": "s1"},
                {"role": "assistant", "content": "one", "session_id": "s1"},
                {"role": "user", "content": "second", "session_id": "s1"},
            ],
            config=ExecutorConfig(model=None, extra={"reasoning_effort": "high"}),
        )

    _run(scenario())
    first_init = next(r for r in first_peer.requests if r["method"] == "initialize")
    assert first_init["params"]["reasoningEffort"] == "medium"
    second_init = next(r for r in second_peer.requests if r["method"] == "initialize")
    assert second_init["params"]["reasoningEffort"] == "high"
    assert any(r["method"] == "session/resume" for r in second_peer.requests)
    prompt = next(r for r in second_peer.requests if r["method"] == "session/prompt")
    assert prompt["params"]["contentBlocks"][0]["text"] == "second"


def test_an_unknown_effort_fails_the_turn_without_spawning() -> None:
    peer = _ScriptedPeer(events=[])
    config = ExecutorConfig(model=None, extra={"reasoning_effort": "turbo"})
    events = _run(_collect(_executor(peer), config=config))
    assert isinstance(events[0], ExecutorError)
    assert events[0].retryable is False
    assert peer.requests == []
