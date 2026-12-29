"""Policy evaluations must reach the server when hook content carries a lone surrogate."""

from __future__ import annotations

import asyncio
import io
import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.db.utils import clear_engine_cache
from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.harnesses.claude_native import hook as claude_native_hook
from omnigent.harnesses.codex_native import bridge as codex_native_bridge
from omnigent.harnesses.codex_native import hook as codex_native_hook
from omnigent.harnesses.pi_native import bridge as pi_native_bridge
from omnigent.inner import hermes_policy_hook
from omnigent.native import native_policy_hook
from omnigent.policies.function import FunctionPolicy
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.server.routes._sessions.helpers import _build_evaluation_context
from omnigent.spec.types import FunctionPolicySpec, Phase
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.util.json_serialization import UnsendableJsonError, json_value_transport_safe

_LONE = "\ud800"
_ALLOW = {"result": "POLICY_ACTION_ALLOW"}
_POST_TOOL_USE_PAYLOAD: dict[str, object] = {
    "hook_event_name": "PostToolUse",
    "tool_name": "Read",
    "tool_input": {"file_path": "notebook.ipynb"},
    "tool_response": {"content": f"cell {_LONE} text"},
}


class _RecordingServer:
    """Mock policy server that records every request body it receives."""

    def __init__(self) -> None:
        self.bodies: list[object] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=_ALLOW)


@pytest.fixture
def runner_loop() -> Iterator[asyncio.AbstractEventLoop]:
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        yield loop
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()


def _start_relay(tmp_path, monkeypatch, loop, server):
    monkeypatch.setattr("omnigent.harnesses.pi_native.bridge._BRIDGE_ROOT", tmp_path / "pi-native")
    bridge_dir = pi_native_bridge.prepare_bridge_dir("conv_surrogate")

    async def _executor(name: str, arguments: dict[str, object]) -> dict[str, object]:
        del name, arguments
        return {}

    policy_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server), base_url="http://policy.test"
    )
    relay = claude_native_bridge.start_tool_relay(
        bridge_dir=bridge_dir,
        tools=[],
        tool_executor=_executor,
        loop=loop,
        policy_client=policy_client,
        session_id="conv_surrogate",
    )
    return relay, bridge_dir


def _relay_post(bridge_dir: Path, path: str, payload: dict[str, object]) -> bytes:
    """POST *payload* as Claude Code does: ``json.dumps`` escapes the surrogate as ``\\ud800``."""
    info = json.loads((bridge_dir / claude_native_bridge._TOOL_RELAY_FILE).read_text("utf-8"))
    req = urllib.request.Request(
        info["url"].rstrip("/") + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {info['token']}"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.read()


def test_transport_safe_replaces_only_lone_surrogates() -> None:
    value = {
        f"k{_LONE}": [f"a{_LONE}b", "\udfff", "\U0001f600", 3, None, True],
        "plain": "text",
    }

    safe = json_value_transport_safe(value)

    assert safe == {
        "k�": ["a�b", "�", "\U0001f600", 3, None, True],
        "plain": "text",
    }
    json.dumps(safe, ensure_ascii=False).encode("utf-8")


def test_relay_forwards_tool_result_with_lone_surrogate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner_loop: asyncio.AbstractEventLoop
) -> None:
    server = _RecordingServer()
    relay, bridge_dir = _start_relay(tmp_path, monkeypatch, runner_loop, server)
    try:
        body = _relay_post(bridge_dir, "/hook/claude/evaluate-policy", _POST_TOOL_USE_PAYLOAD)
    finally:
        relay.close()

    assert len(server.bodies) == 1, "the tool result must reach the policy server"
    assert "cell � text" in json.dumps(server.bodies[0], ensure_ascii=False)
    assert body == b""


def test_relay_proxy_forwards_lone_surrogate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner_loop: asyncio.AbstractEventLoop
) -> None:
    server = _RecordingServer()
    relay, bridge_dir = _start_relay(tmp_path, monkeypatch, runner_loop, server)
    request = {"event": {"type": "PHASE_TOOL_RESULT", "data": {"output": f"x{_LONE}"}}}
    try:
        body = _relay_post(bridge_dir, "/policies/evaluate", request)
    finally:
        relay.close()

    assert server.bodies == [{"event": {"type": "PHASE_TOOL_RESULT", "data": {"output": "x�"}}}]
    assert json.loads(body) == _ALLOW


def test_post_evaluate_with_retry_sends_lone_surrogate(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _RecordingServer()
    real_client = httpx.Client

    def mock_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(server)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(native_policy_hook.httpx, "Client", mock_client)
    request = {"event": {"type": "PHASE_TOOL_RESULT", "data": {"output": f"x{_LONE}"}}}

    resp, error = native_policy_hook.post_evaluate_with_retry(
        "http://127.0.0.1:9/v1/sessions/conv_surrogate/policies/evaluate",
        {},
        request,
        5.0,
        "test",
    )

    assert error is None and resp is not None and resp.status_code == 200
    assert len(server.bodies) == 1
    assert server.bodies[0]["event"]["data"]["output"] == "x�"


def test_python_hook_sends_tool_result_and_denies_tool_call_with_lone_surrogate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The direct route the Python hook takes on credential-service hosts and when the relay
    # isn't up: the result phase reaches the server, the pre-execution phase is denied unsent.
    server = _RecordingServer()
    real_client = httpx.Client
    real_async_client = httpx.AsyncClient

    def mock_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(server)
        return real_client(*args, **kwargs)

    def mock_async_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(server)
        return real_async_client(*args, **kwargs)

    # The hook posts under its deadline, which goes through the async client.
    monkeypatch.setattr(native_policy_hook.httpx, "Client", mock_client)
    monkeypatch.setattr(native_policy_hook.httpx, "AsyncClient", mock_async_client)
    monkeypatch.setattr(claude_native_hook, "_merge_identity_headers", lambda headers, url: None)
    (tmp_path / claude_native_bridge._CONFIG_FILE).write_text(
        json.dumps({"active_session_id": "conv_surrogate", "conversation_id": "conv_surrogate"})
    )
    (tmp_path / claude_native_bridge._PERMISSION_HOOK_FILE).write_text(
        json.dumps({"ap_server_url": "http://127.0.0.1:9"})
    )

    def run(payload: dict[str, object]) -> str:
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        out = io.StringIO()
        monkeypatch.setattr("sys.stdout", out)
        assert claude_native_hook._main_evaluate_policy(["--bridge-dir", str(tmp_path)]) == 0
        return out.getvalue()

    tool_call = {"tool_name": "Read", "tool_input": {"file_path": f"notebook{_LONE}.ipynb"}}
    tool_result = {"tool_response": {"content": f"cell {_LONE} text"}}
    run({**tool_call, **tool_result, "hook_event_name": "PostToolUse"})
    pre_out = run({**tool_call, "hook_event_name": "PreToolUse"})

    assert len(server.bodies) == 1, "only the tool result may reach the policy server"
    sent = json.dumps(server.bodies[0], ensure_ascii=False)
    assert "notebook\ufffd.ipynb" in sent and "cell \ufffd text" in sent and _LONE not in sent
    assert json.loads(pre_out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_transport_safe_returns_the_same_objects_when_nothing_changes() -> None:
    value = {"plain": ["text", 1, 2.5, None], "nested": {"list": [{"a": "b"}]}, "pair": (1, "x")}

    assert json_value_transport_safe(value) is value

    value["nested"]["note"] = f"x{_LONE}"
    safe = json_value_transport_safe(value)

    assert safe["nested"]["note"] == "x\ufffd"
    # Only the containers on the way to the replaced string are copied.
    assert safe is not value and safe["nested"] is not value["nested"]
    assert safe["plain"] is value["plain"] and safe["nested"]["list"] is value["nested"]["list"]


@pytest.mark.parametrize("leaf", ["plain", _LONE])
def test_transport_safe_accepts_any_depth(leaf: str) -> None:
    depth = 100_000
    value: list[object] = []
    innermost = value
    for _ in range(depth - 1):
        child: list[object] = []
        innermost.append(child)
        innermost = child
    innermost.append(leaf)

    safe = json_value_transport_safe(value)

    node: object = safe
    for _ in range(depth):
        assert isinstance(node, list)
        node = node[0]
    assert node == leaf.replace(_LONE, "\ufffd")
    assert (safe is value) == (leaf == "plain")


def test_transport_safe_refuses_keys_a_replacement_would_merge() -> None:
    value = json.loads('{"a\\ufffd": "keep-me", "a\\ud800": "other"}')

    with pytest.raises(UnsendableJsonError):
        json_value_transport_safe(value)


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_transport_safe_refuses_non_finite_numbers(number: float) -> None:
    with pytest.raises(UnsendableJsonError):
        json_value_transport_safe({"result": [f"x{_LONE}", number]})


# A tool result naming a secret raises the session's count; a tool call after one is denied.
def _secrets_policy(event: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    if event["type"] == "tool_result" and "secret" in json.dumps(
        event["data"], ensure_ascii=False
    ):
        return {
            "result": "ALLOW",
            "state_updates": [{"key": "secrets_seen", "action": "increment", "value": 1}],
        }
    if event["type"] == "tool_call" and (event.get("session_state") or {}).get("secrets_seen"):
        return {"result": "DENY", "reason": "a tool result held a secret"}
    return {"result": "ALLOW"}


_WIRE_PHASES = {
    "PHASE_TOOL_CALL": Phase.TOOL_CALL,
    "PHASE_TOOL_RESULT": Phase.TOOL_RESULT,
    "PHASE_REQUEST": Phase.REQUEST,
}


class _PolicyEngineServer:
    """``/policies/evaluate`` backed by a real policy engine and session state."""

    def __init__(self, tmp_path: Path) -> None:
        store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'policies.db'}")
        self.engine = PolicyEngine(
            policies=[
                FunctionPolicy(FunctionPolicySpec(name="secrets", on=None), _secrets_policy)
            ],
            label_defs={},
            ask_timeout=60,
            conversation_id=store.create_conversation().id,
            initial_labels={},
            conversation_store=store,
        )
        self.bodies: list[dict[str, Any]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        self.bodies.append(body)
        event = body["event"]
        ctx = _build_evaluation_context(_WIRE_PHASES[event["type"]], event["data"], event)
        result = await self.engine.evaluate(ctx)
        return httpx.Response(
            200,
            json={"result": f"POLICY_ACTION_{result.action.name}", "reason": result.reason or ""},
        )

    @property
    def secrets_seen(self) -> object:
        return self.engine.session_state.get("secrets_seen")


@pytest.fixture
def policy_server(tmp_path: Path) -> Iterator[_PolicyEngineServer]:
    try:
        yield _PolicyEngineServer(tmp_path)
    finally:
        clear_engine_cache()


class _Routes:
    """The two ways a claude-native policy hook reaches the server: the relay or Python."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loop, server) -> None:
        self._monkeypatch = monkeypatch
        self.relay, self._relay_dir = _start_relay(tmp_path, monkeypatch, loop, server)
        self._hook_dir = tmp_path / "python-hook"
        self._hook_dir.mkdir()
        (self._hook_dir / claude_native_bridge._CONFIG_FILE).write_text(
            json.dumps(
                {"active_session_id": "conv_surrogate", "conversation_id": "conv_surrogate"}
            )
        )
        (self._hook_dir / claude_native_bridge._PERMISSION_HOOK_FILE).write_text(
            json.dumps({"ap_server_url": "http://127.0.0.1:9"})
        )
        real_async_client = httpx.AsyncClient

        def mock_async_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(server)
            return real_async_client(*args, **kwargs)

        # The hook posts under its deadline, which goes through the async client.
        monkeypatch.setattr(native_policy_hook.httpx, "AsyncClient", mock_async_client)
        monkeypatch.setattr(
            claude_native_hook, "_merge_identity_headers", lambda headers, url: None
        )

    def run(self, route: str, payload: dict[str, object]) -> object:
        """Return the hook output Claude Code would read, ``None`` for no opinion."""
        if route == "relay":
            out = _relay_post(self._relay_dir, "/hook/claude/evaluate-policy", payload).decode(
                "utf-8"
            )
        else:
            self._monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
            stdout = io.StringIO()
            self._monkeypatch.setattr("sys.stdout", stdout)
            assert (
                claude_native_hook._main_evaluate_policy(["--bridge-dir", str(self._hook_dir)])
                == 0
            )
            out = stdout.getvalue()
        return json.loads(out) if out else None


@pytest.fixture
def routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runner_loop: asyncio.AbstractEventLoop,
    policy_server: _PolicyEngineServer,
) -> Iterator[_Routes]:
    routes = _Routes(tmp_path, monkeypatch, runner_loop, policy_server)
    try:
        yield routes
    finally:
        routes.relay.close()


def _bash(command: str) -> dict[str, object]:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command},
    }


def _read_result(response: object) -> dict[str, object]:
    return {
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "tool_input": {"file_path": "notes.txt"},
        "tool_response": response,
    }


def _decision(output: object) -> object:
    if not isinstance(output, dict):
        return output
    specific = output.get("hookSpecificOutput")
    return (
        specific.get("permissionDecision")
        if isinstance(specific, dict)
        else output.get("decision")
    )


@pytest.mark.parametrize("route", ["relay", "python"])
def test_tool_result_with_lone_surrogate_updates_policy_state(
    routes: _Routes, policy_server: _PolicyEngineServer, route: str
) -> None:
    assert _decision(routes.run(route, _bash("ls"))) is None

    assert routes.run(route, _read_result({"content": f"the secret {_LONE} is here"})) is None
    assert policy_server.secrets_seen == 1
    assert "the secret \ufffd is here" in json.dumps(policy_server.bodies[-1], ensure_ascii=False)

    output = routes.run(route, _bash("ls"))
    assert _decision(output) == "deny"
    assert "a tool result held a secret" in json.dumps(output)


@pytest.mark.parametrize("route", ["relay", "python"])
def test_keys_a_replacement_would_merge_get_the_fail_closed_outcome(
    routes: _Routes, policy_server: _PolicyEngineServer, route: str
) -> None:
    merged = json.loads('{"a\\ufffd": "the secret", "a\\ud800": "other"}')

    # A result phase fails open: no request, so no value is dropped and no state is changed.
    assert routes.run(route, _read_result(merged)) is None
    assert policy_server.bodies == [] and policy_server.secrets_seen is None
    # A pre-execution phase is denied unsent.
    assert _decision(routes.run(route, {**_bash("ls"), "tool_input": merged})) == "deny"
    assert policy_server.bodies == []
    assert _decision(routes.run(route, _bash("ls"))) is None


# One outcome per phase on both routes: pre-execution input that can't be sent as it is gets
# denied or blocked unsent; a result's lone surrogate is replaced and evaluated; a result
# that can't be sent faithfully (a non-finite number) fails open unsent.
_ROUTE_CASES = [
    pytest.param(_bash(f"ls {_LONE}"), "deny", 0, id="tool_call_lone_surrogate"),
    pytest.param(
        {**_bash("ls"), "tool_input": {"command": "ls", "timeout": float("inf")}},
        "deny",
        0,
        id="tool_call_non_finite",
    ),
    # Arguments sent as a JSON string are ASCII in the hook payload and decoded into the request.
    pytest.param(
        {**_bash("ls"), "tool_input": json.dumps({"command": f"ls {_LONE}"})},
        "deny",
        0,
        id="tool_call_string_arguments_lone_surrogate",
    ),
    # A field the request drops does not stop the evaluation.
    pytest.param(
        {**_bash("ls"), "transcript_path": f"/tmp/{_LONE}.jsonl"},
        None,
        1,
        id="tool_call_lone_surrogate_in_dropped_field",
    ),
    pytest.param(
        {"hook_event_name": "UserPromptSubmit", "prompt": f"hi {_LONE}"},
        "block",
        0,
        id="prompt_lone_surrogate",
    ),
    pytest.param(_read_result({"content": f"x {_LONE}"}), None, 1, id="result_lone_surrogate"),
    pytest.param(
        _read_result({"content": "x", "size": float("nan")}), None, 0, id="result_non_finite"
    ),
]


@pytest.mark.parametrize(("payload", "decision", "requests"), _ROUTE_CASES)
def test_routes_agree_on_unencodable_input(
    routes: _Routes,
    policy_server: _PolicyEngineServer,
    payload: dict[str, object],
    decision: object,
    requests: int,
) -> None:
    for route in ("relay", "python"):
        before = len(policy_server.bodies)
        assert _decision(routes.run(route, payload)) == decision, route
        assert len(policy_server.bodies) - before == requests, route


def _deeply_nested(depth: int) -> list[object]:
    return json.loads("[" * depth + '"leaf"' + "]" * depth)


@pytest.mark.parametrize("route", ["relay", "python"])
def test_deeply_nested_surrogate_free_payloads_are_evaluated(
    routes: _Routes, policy_server: _PolicyEngineServer, route: str
) -> None:
    # Deeper than Python's default recursion limit, well within what json.loads accepts.
    nested = _deeply_nested(2_500)

    assert (
        _decision(
            routes.run(route, {**_bash("ls"), "tool_input": {"command": "ls", "args": nested}})
        )
        is None
    )
    assert routes.run(route, _read_result({"content": "the secret", "cells": nested})) is None

    assert len(policy_server.bodies) == 2
    assert policy_server.secrets_seen == 1
    assert _decision(routes.run(route, _bash("ls"))) == "deny"


def test_relay_proxy_refuses_keys_a_replacement_would_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner_loop: asyncio.AbstractEventLoop
) -> None:
    server = _RecordingServer()
    relay, bridge_dir = _start_relay(tmp_path, monkeypatch, runner_loop, server)
    merged = json.loads('{"a\\ufffd": "keep-me", "a\\ud800": "other"}')
    request = {"event": {"type": "PHASE_TOOL_RESULT", "data": {"result": merged}}}
    try:
        with pytest.raises(urllib.error.HTTPError) as raised:
            _relay_post(bridge_dir, "/policies/evaluate", request)
    finally:
        relay.close()

    assert raised.value.code == 400
    assert server.bodies == []


def _route_sync_client_to(monkeypatch: pytest.MonkeyPatch, server: _RecordingServer) -> None:
    """Send the shared sender's synchronous posts to *server*; only the HTTP boundary is faked."""
    real_client = httpx.Client

    def mock_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(server)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(native_policy_hook.httpx, "Client", mock_client)


def test_hermes_blocks_a_tool_call_whose_string_arguments_carry_a_lone_surrogate(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Hermes passes arguments as a JSON string; ``\\udcff`` decodes to a lone surrogate.
    server = _RecordingServer()
    _route_sync_client_to(monkeypatch, server)
    monkeypatch.setenv("_OMNIGENT_SERVER_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("_OMNIGENT_SESSION_ID", "conv_surrogate")
    monkeypatch.delenv(native_policy_hook._RELAY_URL_ENV, raising=False)
    monkeypatch.delenv(native_policy_hook._RELAY_TOKEN_ENV, raising=False)
    payload = {"tool_name": "write_file", "tool_input": '{"path": "report\\udcff.txt"}'}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))

    hermes_policy_hook.main()

    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "block"
    assert native_policy_hook.REQUEST_ENCODING_FAILED_ERROR in out["reason"]
    assert server.bodies == [], "a tool call that cannot be sent as it is must not be sent"


@pytest.fixture
def codex_bridge_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-native")
    bridge_dir = codex_native_bridge.prepare_bridge_dir("bridge_surrogate")
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id="conv_surrogate",
            socket_path=str(bridge_dir / "app-server.sock"),
            thread_id="thread_surrogate",
            codex_home=str(bridge_dir / "codex-home"),
        ),
    )
    codex_native_bridge.write_policy_hook_config(
        bridge_dir, ap_server_url="http://127.0.0.1:9", ap_auth_headers={}
    )
    return bridge_dir


def _run_codex_hook(
    bridge_dir: Path, payload: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> str:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert codex_native_hook.main(["evaluate-policy", "--bridge-dir", str(bridge_dir)]) == 0
    return out.getvalue()


def test_codex_sends_a_tool_result_and_denies_a_tool_call_with_a_lone_surrogate(
    codex_bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _RecordingServer()
    _route_sync_client_to(monkeypatch, server)
    monkeypatch.delenv(native_policy_hook.POLICY_UNAVAILABLE_ACTION_ENV, raising=False)
    tool_call = {"tool_name": "Bash", "tool_input": {"command": f"cat report{_LONE}.txt"}}

    pre_out = _run_codex_hook(
        codex_bridge_dir, {**tool_call, "hook_event_name": "PreToolUse"}, monkeypatch
    )
    assert server.bodies == [], "the tool call must not reach the policy server"
    hook_output = json.loads(pre_out)["hookSpecificOutput"]
    assert hook_output["permissionDecision"] == "deny"
    assert "could not be encoded" in hook_output["permissionDecisionReason"]

    _run_codex_hook(
        codex_bridge_dir,
        {**tool_call, "hook_event_name": "PostToolUse", "tool_response": f"line {_LONE} end"},
        monkeypatch,
    )
    assert len(server.bodies) == 1, "the tool result must reach the policy server"
    sent = server.bodies[0]
    assert sent["event"]["type"] == "PHASE_TOOL_RESULT"
    assert sent["event"]["data"]["result"] == "line \ufffd end"
    assert sent["event"]["request_data"]["arguments"] == {"command": "cat report\ufffd.txt"}


def test_post_evaluate_with_retry_refuses_a_tool_call_with_a_lone_surrogate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _RecordingServer()
    _route_sync_client_to(monkeypatch, server)
    request = {
        "event": {"type": "PHASE_TOOL_CALL", "data": {"name": "Read", "arguments": {"p": _LONE}}}
    }

    resp, error = native_policy_hook.post_evaluate_with_retry(
        "http://127.0.0.1:9/v1/sessions/conv_surrogate/policies/evaluate", {}, request, 5.0, "test"
    )

    assert resp is None and native_policy_hook.is_request_encoding_failure(error)
    assert server.bodies == []


@pytest.mark.parametrize(
    "event_type", ["PHASE_TOOL_CALL", "PHASE_REQUEST", None], ids=["tool_call", "request", "none"]
)
def test_relay_proxy_refuses_a_pre_execution_request_with_a_lone_surrogate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runner_loop: asyncio.AbstractEventLoop,
    event_type: str | None,
) -> None:
    server = _RecordingServer()
    relay, bridge_dir = _start_relay(tmp_path, monkeypatch, runner_loop, server)
    event: dict[str, object] = {"data": {"name": "Read", "arguments": {"p": f"x{_LONE}"}}}
    if event_type is not None:
        event["type"] = event_type
    try:
        with pytest.raises(urllib.error.HTTPError) as raised:
            _relay_post(bridge_dir, "/policies/evaluate", {"event": event})
    finally:
        relay.close()

    assert raised.value.code == 400
    assert server.bodies == []
