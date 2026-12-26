"""Native policy hooks must not enforce a verdict the tool relay gives for a previous session.

After a terminal transfer such as ``/clear``, ``tool_relay.json`` can still name the old session
while the bridge serves a new one. The relay evaluates the old session's policies, so the hook
must evaluate the current session directly, or fail closed when it has no direct route.
"""

from __future__ import annotations

import asyncio
import io
import json
import threading
import time
import types
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.claude_native import bridge as claude_bridge
from omnigent.harnesses.claude_native import hook as claude_hook
from omnigent.harnesses.codex_native import bridge as codex_bridge
from omnigent.harnesses.codex_native import hook as codex_hook
from omnigent.native import native_policy_hook
from omnigent.runner import _entry
from omnigent.runner import app as runner_app

CURRENT = "sess_current"
PREVIOUS = "sess_previous"
RELAY = ("http://127.0.0.1:9/relay", "relay-token")
AP_SERVER = "https://server.example.test"
PAYLOAD = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}}


class _Response:
    content = b"{}"

    def json(self) -> dict[str, Any]:
        return {}


def _run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    harness: str,
    *,
    relay_session: str | None,
    ap_server_url: str | None,
) -> tuple[list[str], str]:
    posted: list[str] = []

    def fake_post(url, headers, request, timeout, label, reauth=None, **kwargs):  # type: ignore[no-untyped-def]
        posted.append(url)
        return _Response(), None

    relay = None if relay_session is None else (*RELAY, relay_session)
    config: dict[str, object] = {} if ap_server_url is None else {"ap_server_url": ap_server_url}
    monkeypatch.setattr(native_policy_hook, "read_relay_policy_config", lambda bridge_dir: relay)
    monkeypatch.setattr(native_policy_hook, "post_evaluate_with_retry", fake_post)
    monkeypatch.setattr(native_policy_hook, "policy_hook_reauth", lambda url, headers: None)
    monkeypatch.setattr(
        native_policy_hook, "evaluation_response_to_hook_output", lambda event, resp: None
    )
    if harness == "codex":
        monkeypatch.setattr(codex_hook, "read_relay_policy_config", lambda bridge_dir: relay)
        monkeypatch.setattr(codex_hook, "post_evaluate_with_retry", fake_post)
        monkeypatch.setattr(codex_hook, "policy_hook_reauth", lambda url, headers: None)
        monkeypatch.setattr(
            codex_hook, "evaluation_response_to_hook_output", lambda event, resp: None
        )
        monkeypatch.setattr(
            codex_hook,
            "read_bridge_state",
            lambda bridge_dir: types.SimpleNamespace(session_id=CURRENT),
        )
        monkeypatch.setattr(codex_hook, "read_policy_hook_config", lambda bridge_dir: config)
        monkeypatch.setattr(codex_hook, "read_codex_config_model", lambda bridge_dir: None)
        entry = codex_hook._main_evaluate_policy
    else:
        monkeypatch.setattr(claude_hook, "read_active_session_id", lambda bridge_dir: CURRENT)
        monkeypatch.setattr(claude_hook, "read_permission_hook_config", lambda bridge_dir: config)
        monkeypatch.setattr(claude_hook, "read_claude_status_model", lambda bridge_dir: None)
        monkeypatch.setattr(claude_hook, "_merge_identity_headers", lambda headers, url: None)
        entry = claude_hook._main_evaluate_policy

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(PAYLOAD)))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert entry(["--bridge-dir", str(tmp_path)]) == 0
    return posted, out.getvalue()


HARNESSES = ["codex", "claude"]


@pytest.mark.parametrize("harness", HARNESSES)
def test_relay_for_current_session_is_used(monkeypatch, tmp_path, harness) -> None:  # type: ignore[no-untyped-def]
    posted, _ = _run(
        monkeypatch, tmp_path, harness, relay_session=CURRENT, ap_server_url=AP_SERVER
    )
    assert posted == [native_policy_hook.relay_policy_evaluate_url(RELAY[0])]


@pytest.mark.parametrize("harness", HARNESSES)
def test_trailing_relay_is_bypassed_for_the_direct_route(monkeypatch, tmp_path, harness) -> None:  # type: ignore[no-untyped-def]
    posted, _ = _run(
        monkeypatch, tmp_path, harness, relay_session=PREVIOUS, ap_server_url=AP_SERVER
    )
    assert posted == [f"{AP_SERVER}/v1/sessions/{CURRENT}/policies/evaluate"]


@pytest.mark.parametrize("harness", HARNESSES)
def test_trailing_relay_without_a_direct_route_fails_closed(
    monkeypatch, tmp_path, harness
) -> None:  # type: ignore[no-untyped-def]
    posted, output = _run(
        monkeypatch, tmp_path, harness, relay_session=PREVIOUS, ap_server_url=None
    )
    assert posted == []
    decision = json.loads(output)["hookSpecificOutput"]["permissionDecision"]
    assert decision == "ask"


@pytest.mark.parametrize("harness", HARNESSES)
def test_no_relay_and_no_direct_route_has_no_opinion(monkeypatch, tmp_path, harness) -> None:  # type: ignore[no-untyped-def]
    posted, output = _run(monkeypatch, tmp_path, harness, relay_session=None, ap_server_url=None)
    assert (posted, output) == ([], "")


def _post_relay_evaluate(
    tmp_path: Path, *, relay_session: str, active_session: str
) -> tuple[int, list[str]]:
    """Post a policy hook to a relay with the given session identities."""
    (tmp_path / "bridge.json").write_text(json.dumps({"active_session_id": active_session}))
    evaluated: list[str] = []

    def policy_server(request: httpx.Request) -> httpx.Response:
        evaluated.append(request.url.path)
        return httpx.Response(200, json={"result": "allow"})

    async def unused_tool_executor(name, arguments):  # type: ignore[no-untyped-def]
        raise AssertionError("policy hooks must not invoke the tool executor")

    async def exercise() -> int:
        async with httpx.AsyncClient(
            base_url="https://server.example.test", transport=httpx.MockTransport(policy_server)
        ) as policy_client:
            handler = claude_bridge._tool_relay_handler_factory(
                "relay-token",
                unused_tool_executor,
                asyncio.get_running_loop(),
                policy_client=policy_client,
                session_id=relay_session,
                bridge_dir=tmp_path,
            )
            with ThreadingHTTPServer(("127.0.0.1", 0), handler) as relay:
                thread = threading.Thread(target=relay.serve_forever, daemon=True)
                thread.start()

                def post() -> int:
                    request = urllib.request.Request(
                        f"http://127.0.0.1:{relay.server_port}/hook/claude/evaluate-policy",
                        data=json.dumps(PAYLOAD).encode(),
                        headers={
                            "Authorization": "Bearer relay-token",
                            "Content-Type": "application/json",
                        },
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(request, timeout=10) as response:
                            return response.status
                    except urllib.error.HTTPError as error:
                        return error.code

                try:
                    return await asyncio.to_thread(post)
                finally:
                    await asyncio.to_thread(relay.shutdown)
                    await asyncio.to_thread(thread.join)

    return asyncio.run(exercise()), evaluated


def test_claude_relay_refuses_to_evaluate_for_a_session_the_bridge_left(tmp_path: Path) -> None:
    # The installed hook is curl-first; a non-2xx answer sends it to the Python hook, which
    # evaluates the active session.
    status, evaluated = _post_relay_evaluate(
        tmp_path, relay_session=PREVIOUS, active_session=CURRENT
    )
    assert status == 409
    assert evaluated == []


def test_claude_relay_evaluates_its_own_active_session(tmp_path: Path) -> None:
    status, evaluated = _post_relay_evaluate(
        tmp_path, relay_session=CURRENT, active_session=CURRENT
    )
    assert status == 200
    assert evaluated == [f"/v1/sessions/{CURRENT}/policies/evaluate"]


def _run_codex_hook(monkeypatch: pytest.MonkeyPatch, bridge_dir: Path) -> str:
    """Run the real Codex evaluate-policy hook once against bridge_dir, for session CURRENT."""
    monkeypatch.setattr(
        codex_hook,
        "read_bridge_state",
        lambda bridge_dir: types.SimpleNamespace(session_id=CURRENT),
    )
    monkeypatch.setattr(codex_hook, "read_codex_config_model", lambda bridge_dir: None)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(PAYLOAD)))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert codex_hook._main_evaluate_policy(["--bridge-dir", str(bridge_dir)]) == 0
    return out.getvalue()


def test_inbound_codex_transfer_starts_a_relay_the_hook_then_uses(monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(codex_bridge, "_BRIDGE_ROOT", tmp_path)
    labels = {codex_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: "bridge_shared"}
    bridge_dir = codex_bridge.bridge_dir_for_bridge_id("bridge_shared")
    bridge_dir.mkdir(parents=True)
    evaluated: list[str] = []

    def policy_server(request: httpx.Request) -> httpx.Response:
        evaluated.append(request.url.path)
        return httpx.Response(200, json={"result": "allow"})

    async def unused_tool_executor(name, arguments):  # type: ignore[no-untyped-def]
        raise AssertionError("policy hooks must not invoke the tool executor")

    async def exercise() -> tuple[str, str]:
        async with httpx.AsyncClient(
            base_url=AP_SERVER, transport=httpx.MockTransport(policy_server)
        ) as policy_client:
            relays = []

            # Start the real relay without the runner app.
            async def start_relay(
                session_id, *, explicit_bridge_dir, await_notify, bridge_owner_session_ids=None
            ):  # type: ignore[no-untyped-def]
                relays.append(
                    claude_bridge.start_tool_relay(
                        bridge_dir=explicit_bridge_dir,
                        tools=[],
                        tool_executor=unused_tool_executor,
                        loop=asyncio.get_running_loop(),
                        policy_client=policy_client,
                        session_id=session_id,
                    )
                )

            try:
                await start_relay(PREVIOUS, explicit_bridge_dir=bridge_dir, await_notify=False)
                before = await asyncio.to_thread(_run_codex_hook, monkeypatch, bridge_dir)
                await runner_app._start_codex_relay_for_inbound_transfer(
                    CURRENT,
                    server_client=None,
                    session_labels=labels,
                    ensure_comment_relay=start_relay,
                )
                after = await asyncio.to_thread(_run_codex_hook, monkeypatch, bridge_dir)
            finally:
                for relay in relays:
                    await asyncio.to_thread(relay.close)
            return before, after

    before, after = asyncio.run(exercise())
    # No policy_hook.json here, so the relay is the only route: the previous session's is refused.
    assert json.loads(before)["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert "permissionDecision" not in after
    assert evaluated == [f"/v1/sessions/{CURRENT}/policies/evaluate"]


def test_codex_hook_keeps_a_reminted_bearer_for_the_next_hook(monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    presented: list[str] = []
    minted: list[str] = []

    class PolicyServer(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            bearer = self.headers["Authorization"]
            presented.append(bearer)
            body = b'{"result": "allow"}' if bearer == "Bearer reminted" else b""
            self.send_response(200 if body else 401)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    def mint() -> str:
        minted.append("reminted")
        return "reminted"

    monkeypatch.setattr(_entry, "_make_auth_token_factory", lambda server_url=None, **kwargs: mint)
    with ThreadingHTTPServer(("127.0.0.1", 0), PolicyServer) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            codex_bridge.write_policy_hook_config(
                tmp_path,
                ap_server_url=f"http://127.0.0.1:{server.server_port}",
                ap_auth_headers={"Authorization": "Bearer launch"},
            )
            _run_codex_hook(monkeypatch, tmp_path)
            _run_codex_hook(monkeypatch, tmp_path)
        finally:
            server.shutdown()
            thread.join()

    assert presented == ["Bearer launch", "Bearer reminted", "Bearer reminted"]
    assert minted == ["reminted"]


def _post_tool_relay(
    bridge_dir: Path,
    path: str,
    body: dict[str, Any],
    *,
    relay_session: str | None,
    active_session: str | None,
) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    """POST body to path on a relay serving relay_session; bridge.json names active_session if set.

    Returns the JSON answer, the tool names the relay's executor ran, and the payloads its
    file-change observer recorded.
    """
    if active_session is not None:
        (bridge_dir / "bridge.json").write_text(json.dumps({"active_session_id": active_session}))
    executed: list[str] = []
    observed: list[dict[str, Any]] = []

    async def tool_executor(name, arguments):  # type: ignore[no-untyped-def]
        executed.append(name)
        return {"content": [{"type": "text", "text": "ran"}]}

    async def file_change_observer(payload):  # type: ignore[no-untyped-def]
        observed.append(payload)

    async def exercise() -> dict[str, Any]:
        handler = claude_bridge._tool_relay_handler_factory(
            "relay-token",
            tool_executor,
            asyncio.get_running_loop(),
            session_id=relay_session,
            bridge_dir=bridge_dir,
            file_change_observer=file_change_observer,
        )
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as relay:
            thread = threading.Thread(target=relay.serve_forever, daemon=True)
            thread.start()

            def post() -> dict[str, Any]:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{relay.server_port}{path}",
                    data=json.dumps(body).encode(),
                    headers={
                        "Authorization": "Bearer relay-token",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=10) as response:
                    return json.loads(response.read().decode().strip().splitlines()[-1])

            try:
                return await asyncio.to_thread(post)
            finally:
                await asyncio.to_thread(relay.shutdown)
                await asyncio.to_thread(thread.join)

    return asyncio.run(exercise()), executed, observed


TOOL_CALL = {"name": "sys_session_list", "arguments": {}}
OBSERVED_TOOL = {
    "hook_event_name": "PostToolUse",
    "tool_name": "Write",
    "tool_input": {"file_path": "a.txt"},
}


def test_relay_runs_no_tool_for_a_session_the_bridge_left(tmp_path: Path) -> None:
    # The relay's executor acts as the relay's own session, so a call that arrives after the
    # bridge moved on must not reach it.
    answer, executed, _ = _post_tool_relay(
        tmp_path, "/tool", TOOL_CALL, relay_session=PREVIOUS, active_session=CURRENT
    )
    assert answer["isError"] is True
    assert executed == []


def test_relay_runs_tools_for_its_own_active_session(tmp_path: Path) -> None:
    answer, executed, _ = _post_tool_relay(
        tmp_path, "/tool", TOOL_CALL, relay_session=CURRENT, active_session=CURRENT
    )
    assert not answer.get("isError")
    assert executed == ["sys_session_list"]


def test_relay_records_no_file_change_for_a_session_the_bridge_left(tmp_path: Path) -> None:
    _, _, observed = _post_tool_relay(
        tmp_path,
        "/hook/observe-tool",
        OBSERVED_TOOL,
        relay_session=PREVIOUS,
        active_session=CURRENT,
    )
    assert observed == []


def test_relay_records_file_changes_for_its_own_active_session(tmp_path: Path) -> None:
    _, _, observed = _post_tool_relay(
        tmp_path,
        "/hook/observe-tool",
        OBSERVED_TOOL,
        relay_session=CURRENT,
        active_session=CURRENT,
    )
    assert observed == [OBSERVED_TOOL]


async def _serve_relay(
    bridge_dir: Path,
    session_id: str | None,
    executed: list[tuple[str | None, str]],
    observed: list[dict[str, Any]],
) -> tuple[ThreadingHTTPServer, str]:
    """Serve one Claude tool relay for session_id; its executor records (session, tool)."""

    async def tool_executor(name, arguments):  # type: ignore[no-untyped-def]
        executed.append((session_id, name))
        return {"content": [{"type": "text", "text": "ran"}]}

    async def file_change_observer(payload):  # type: ignore[no-untyped-def]
        observed.append(payload)

    handler = claude_bridge._tool_relay_handler_factory(
        "relay-token",
        tool_executor,
        asyncio.get_running_loop(),
        session_id=session_id,
        bridge_dir=bridge_dir,
        file_change_observer=file_change_observer,
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_port}"


async def _close_relay(httpd: ThreadingHTTPServer) -> None:
    await asyncio.to_thread(httpd.shutdown)
    httpd.server_close()


def _advertise(bridge_dir: Path, url: str, session_id: str | None) -> None:
    info: dict[str, Any] = {
        "url": url,
        "token": "relay-token",
        "tools": [{"name": "sys_session_list"}],
    }
    if session_id is not None:
        info["session_id"] = session_id
    _replace_json(bridge_dir / "tool_relay.json", info)


def _set_active(bridge_dir: Path, session_id: str) -> None:
    _replace_json(bridge_dir / "bridge.json", {"active_session_id": session_id})


def _replace_json(path: Path, payload: dict[str, Any]) -> None:
    # Replace the file in one step, as the bridge's own writer does, so a reader
    # polling from another thread never sees it empty.
    staged = path.with_name(f".{path.name}.tmp")
    staged.write_text(json.dumps(payload))
    staged.replace(path)


def test_helper_waits_for_the_relay_serving_the_bridge_session(tmp_path: Path) -> None:
    # The new session's relay is advertised only once its MCP tools are listed, so for a while
    # tool_relay.json names the previous session's relay. The helper waits for the advertised
    # relay to serve the bridge's session, then calls it.
    executed: list[tuple[str | None, str]] = []
    _set_active(tmp_path, CURRENT)

    async def exercise() -> dict[str, Any]:
        previous, previous_url = await _serve_relay(tmp_path, PREVIOUS, executed, [])
        current, current_url = await _serve_relay(tmp_path, CURRENT, executed, [])
        _advertise(tmp_path, previous_url, PREVIOUS)
        asyncio.get_running_loop().call_later(0.3, _advertise, tmp_path, current_url, CURRENT)
        try:
            return await asyncio.to_thread(
                claude_bridge._call_relay_tool, tmp_path, "sys_session_list", {}
            )
        finally:
            await _close_relay(previous)
            await _close_relay(current)

    answer = asyncio.run(exercise())
    assert not answer.get("isError")
    assert executed == [(CURRENT, "sys_session_list")]


def test_helper_gives_up_with_the_mcp_error_when_the_relay_never_catches_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(claude_bridge, "_RELAY_SESSION_SETTLE_TIMEOUT_S", 0.5)
    executed: list[tuple[str | None, str]] = []
    _set_active(tmp_path, CURRENT)

    async def exercise() -> dict[str, Any]:
        previous, previous_url = await _serve_relay(tmp_path, PREVIOUS, executed, [])
        _advertise(tmp_path, previous_url, PREVIOUS)
        try:
            return await asyncio.to_thread(
                claude_bridge._call_relay_tool, tmp_path, "sys_session_list", {}
            )
        finally:
            await _close_relay(previous)

    answer = asyncio.run(exercise())
    assert answer["isError"] is True
    assert executed == []


def test_helper_waits_for_bridge_json_to_catch_up_with_the_advertised_relay(
    tmp_path: Path,
) -> None:
    # The forwarder rotates bridge.json after the new relay is advertised.
    executed: list[tuple[str | None, str]] = []
    _set_active(tmp_path, PREVIOUS)

    async def exercise() -> dict[str, Any]:
        current, current_url = await _serve_relay(tmp_path, CURRENT, executed, [])
        _advertise(tmp_path, current_url, CURRENT)
        asyncio.get_running_loop().call_later(0.3, _set_active, tmp_path, CURRENT)
        try:
            return await asyncio.to_thread(
                claude_bridge._call_relay_tool, tmp_path, "sys_session_list", {}
            )
        finally:
            await _close_relay(current)

    answer = asyncio.run(exercise())
    assert not answer.get("isError")
    assert executed == [(CURRENT, "sys_session_list")]


def test_relay_without_a_session_id_serves_calls(tmp_path: Path) -> None:
    # start_tool_relay documents session_id as optional; a relay that names none has nothing
    # to compare against the bridge.
    executed: list[tuple[str | None, str]] = []
    _set_active(tmp_path, CURRENT)

    async def exercise() -> dict[str, Any]:
        relay, url = await _serve_relay(tmp_path, None, executed, [])
        _advertise(tmp_path, url, None)
        try:
            return await asyncio.to_thread(
                claude_bridge._call_relay_tool, tmp_path, "sys_session_list", {}
            )
        finally:
            await _close_relay(relay)

    answer = asyncio.run(exercise())
    assert not answer.get("isError")
    assert executed == [(None, "sys_session_list")]


def test_claude_relay_refuses_calls_when_the_active_session_is_unreadable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    claude_root = tmp_path / "claude-native"
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", claude_root)
    bridge_dir = claude_root / "bridge"
    bridge_dir.mkdir(parents=True)
    # No bridge.json: the active session cannot be read.
    answer, executed, _ = _post_tool_relay(
        bridge_dir, "/tool", TOOL_CALL, relay_session=CURRENT, active_session=None
    )
    assert answer["isError"] is True
    assert executed == []
    _, _, observed = _post_tool_relay(
        bridge_dir,
        "/hook/observe-tool",
        OBSERVED_TOOL,
        relay_session=CURRENT,
        active_session=None,
    )
    assert observed == []


def test_non_claude_relay_keeps_serving_when_the_active_session_is_unreadable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Codex, Antigravity, Hermes and Pi relays run over token-only or absent bridge.json files.
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", tmp_path / "claude-native")
    bridge_dir = tmp_path / "codex-native" / "bridge"
    bridge_dir.mkdir(parents=True)
    answer, executed, _ = _post_tool_relay(
        bridge_dir, "/tool", TOOL_CALL, relay_session=CURRENT, active_session=None
    )
    assert not answer.get("isError")
    assert executed == ["sys_session_list"]
    _, _, observed = _post_tool_relay(
        bridge_dir,
        "/hook/observe-tool",
        OBSERVED_TOOL,
        relay_session=CURRENT,
        active_session=None,
    )
    assert observed == [OBSERVED_TOOL]


def test_helper_calls_a_session_tagged_relay_over_a_token_only_bridge_at_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Codex and the other non-Claude harnesses start session-tagged relays, but their bridge.json
    # names no session. The helper calls the relay without waiting for the settle timeout.
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", tmp_path / "claude-native")
    monkeypatch.setattr(claude_bridge, "_RELAY_SESSION_SETTLE_TIMEOUT_S", 5.0)
    bridge_dir = tmp_path / "codex-native" / "bridge"
    bridge_dir.mkdir(parents=True)
    (bridge_dir / "bridge.json").write_text(json.dumps({"token": "t"}))
    executed: list[tuple[str | None, str]] = []

    async def exercise() -> dict[str, Any]:
        relay, url = await _serve_relay(bridge_dir, CURRENT, executed, [])
        _advertise(bridge_dir, url, CURRENT)
        try:
            return await asyncio.to_thread(
                claude_bridge._call_relay_tool, bridge_dir, "sys_session_list", {}
            )
        finally:
            await _close_relay(relay)

    started = time.monotonic()
    answer = asyncio.run(exercise())
    assert time.monotonic() - started < 2.0
    assert not answer.get("isError")
    assert executed == [(CURRENT, "sys_session_list")]


def test_helper_still_waits_for_an_unreadable_claude_bridge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Under the Claude-native root an unreadable active session is refused by the relay, so the
    # helper keeps waiting and then reports the MCP error.
    claude_root = tmp_path / "claude-native"
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", claude_root)
    monkeypatch.setattr(claude_bridge, "_RELAY_SESSION_SETTLE_TIMEOUT_S", 0.5)
    bridge_dir = claude_root / "bridge"
    bridge_dir.mkdir(parents=True)
    executed: list[tuple[str | None, str]] = []

    async def exercise() -> dict[str, Any]:
        relay, url = await _serve_relay(bridge_dir, CURRENT, executed, [])
        _advertise(bridge_dir, url, CURRENT)
        try:
            return await asyncio.to_thread(
                claude_bridge._call_relay_tool, bridge_dir, "sys_session_list", {}
            )
        finally:
            await _close_relay(relay)

    answer = asyncio.run(exercise())
    assert answer["isError"] is True
    assert executed == []


def test_inbound_claude_transfer_starts_a_relay_the_helper_then_uses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", tmp_path / "claude-native")
    monkeypatch.setattr(claude_bridge, "_RELAY_SESSION_SETTLE_TIMEOUT_S", 5.0)
    monkeypatch.setattr(runner_app, "_CLAUDE_TRANSFER_RELAY_RETRY_BACKOFF_S", 0.01)
    labels = {claude_bridge.BRIDGE_ID_LABEL_KEY: "bridge_shared"}
    bridge_dir = claude_bridge.bridge_dir_for_bridge_id("bridge_shared")
    bridge_dir.mkdir(parents=True)
    _set_active(bridge_dir, CURRENT)
    executed: list[tuple[str | None, str]] = []
    attempts: list[str] = []

    async def exercise() -> dict[str, Any]:
        relays: list[ThreadingHTTPServer] = []

        # Stands in for the runner's relay starter: its first start fails to advertise, as a
        # failed early start does, and a later one succeeds.
        async def start_relay(
            session_id, *, explicit_bridge_dir, await_notify, bridge_owner_session_ids=None
        ):  # type: ignore[no-untyped-def]
            attempts.append(session_id)
            if len(attempts) == 1:
                return
            httpd, url = await _serve_relay(explicit_bridge_dir, session_id, executed, [])
            relays.append(httpd)
            _advertise(explicit_bridge_dir, url, session_id)

        try:
            await runner_app._start_claude_relay_for_inbound_transfer(
                CURRENT,
                server_client=None,
                session_labels=labels,
                ensure_comment_relay=start_relay,
            )
            return await asyncio.to_thread(
                claude_bridge._call_relay_tool, bridge_dir, "sys_session_list", {}
            )
        finally:
            for httpd in relays:
                await _close_relay(httpd)

    answer = asyncio.run(exercise())
    assert not answer.get("isError")
    assert len(attempts) == 2
    assert executed == [(CURRENT, "sys_session_list")]


def test_inbound_claude_transfer_retries_after_a_start_that_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A start that raises (e.g. a failed agent-spec fetch) must not end the retries.
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", tmp_path / "claude-native")
    monkeypatch.setattr(runner_app, "_CLAUDE_TRANSFER_RELAY_RETRY_BACKOFF_S", 0.01)
    labels = {claude_bridge.BRIDGE_ID_LABEL_KEY: "bridge_shared"}
    bridge_dir = claude_bridge.bridge_dir_for_bridge_id("bridge_shared")
    bridge_dir.mkdir(parents=True)
    _set_active(bridge_dir, CURRENT)
    attempts: list[str] = []

    async def start_relay(
        session_id, *, explicit_bridge_dir, await_notify, bridge_owner_session_ids=None
    ):  # type: ignore[no-untyped-def]
        attempts.append(session_id)
        if len(attempts) == 1:
            raise RuntimeError("agent spec fetch failed")
        _advertise(explicit_bridge_dir, "http://127.0.0.1:9/relay", session_id)

    asyncio.run(
        runner_app._start_claude_relay_for_inbound_transfer(
            CURRENT,
            server_client=None,
            session_labels=labels,
            ensure_comment_relay=start_relay,
        )
    )
    assert attempts == [CURRENT, CURRENT]
    assert claude_bridge.tool_relay_session_id(bridge_dir) == CURRENT


def test_inbound_claude_transfer_starts_while_the_bridge_still_names_the_previous_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A rotation binds the new session, which starts this relay, before it moves the
    # bridge to that session, so the start must not treat the previous session as a
    # later transfer, neither before an attempt nor while it backs off.
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", tmp_path / "claude-native")
    monkeypatch.setattr(runner_app, "_CLAUDE_TRANSFER_RELAY_RETRY_BACKOFF_S", 0.01)
    labels = {claude_bridge.BRIDGE_ID_LABEL_KEY: "bridge_shared"}
    bridge_dir = claude_bridge.bridge_dir_for_bridge_id("bridge_shared")
    bridge_dir.mkdir(parents=True)
    _set_active(bridge_dir, PREVIOUS)
    owners: list[frozenset[str] | None] = []

    async def start_relay(
        session_id, *, explicit_bridge_dir, await_notify, bridge_owner_session_ids=None
    ):  # type: ignore[no-untyped-def]
        owners.append(bridge_owner_session_ids)
        if len(owners) == 1:
            # The first start fails, and the rotation then moves the bridge.
            _set_active(explicit_bridge_dir, CURRENT)
            return
        _advertise(explicit_bridge_dir, "http://127.0.0.1:9/relay", session_id)

    asyncio.run(
        runner_app._start_claude_relay_for_inbound_transfer(
            CURRENT,
            server_client=None,
            session_labels=labels,
            ensure_comment_relay=start_relay,
        )
    )
    assert owners == [frozenset({CURRENT, PREVIOUS})] * 2
    assert claude_bridge.tool_relay_session_id(bridge_dir) == CURRENT


def test_inbound_claude_transfer_stops_a_retry_superseded_by_another_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A failed start leaves a backoff; a later transfer takes the bridge during it. The
    # superseded start must not retry and replace the newer session's advertisement.
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", tmp_path / "claude-native")
    monkeypatch.setattr(runner_app, "_CLAUDE_TRANSFER_RELAY_RETRY_BACKOFF_S", 0.01)
    labels = {claude_bridge.BRIDGE_ID_LABEL_KEY: "bridge_shared"}
    bridge_dir = claude_bridge.bridge_dir_for_bridge_id("bridge_shared")
    bridge_dir.mkdir(parents=True)
    _set_active(bridge_dir, CURRENT)
    attempts: list[str] = []
    newer = "sess_newer"

    async def start_relay(
        session_id, *, explicit_bridge_dir, await_notify, bridge_owner_session_ids=None
    ):  # type: ignore[no-untyped-def]
        attempts.append(session_id)
        # The first start fails, and the next transfer takes the bridge before the retry.
        _set_active(explicit_bridge_dir, newer)

    asyncio.run(
        runner_app._start_claude_relay_for_inbound_transfer(
            CURRENT,
            server_client=None,
            session_labels=labels,
            ensure_comment_relay=start_relay,
        )
    )
    assert attempts == [CURRENT]
    assert claude_bridge.read_active_session_id(bridge_dir) == newer


def test_helper_uses_the_advertisement_whose_session_it_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The previous relay's advertisement is read, then replaced by the current one before
    # anything else reads it; the helper must not pair the old URL with the new session.
    monkeypatch.setattr(claude_bridge, "_RELAY_SESSION_SETTLE_TIMEOUT_S", 5.0)
    _set_active(tmp_path, CURRENT)
    executed: list[tuple[str | None, str]] = []

    async def exercise() -> dict[str, Any]:
        old_httpd, old_url = await _serve_relay(tmp_path, PREVIOUS, executed, [])
        new_httpd, new_url = await _serve_relay(tmp_path, CURRENT, executed, [])
        _advertise(tmp_path, old_url, PREVIOUS)
        read_json_file = claude_bridge._read_json_file
        replaced: list[bool] = []

        def read_then_replace(path: Path) -> dict[str, Any]:
            data = read_json_file(path)
            if path.name == "tool_relay.json" and not replaced:
                replaced.append(True)
                _advertise(tmp_path, new_url, CURRENT)
            return data

        monkeypatch.setattr(claude_bridge, "_read_json_file", read_then_replace)
        try:
            return await asyncio.to_thread(
                claude_bridge._call_relay_tool, tmp_path, "sys_session_list", {}
            )
        finally:
            await _close_relay(old_httpd)
            await _close_relay(new_httpd)

    answer = asyncio.run(exercise())
    assert not answer.get("isError")
    assert executed == [(CURRENT, "sys_session_list")]


def test_cancelled_call_stops_waiting_for_a_lagging_relay(tmp_path: Path) -> None:
    # A cancelled MCP call must not sit out the settle timeout, nor reach the relay it names.
    _set_active(tmp_path, CURRENT)
    _advertise(tmp_path, "http://127.0.0.1:9/relay", PREVIOUS)
    cancelled = threading.Event()
    cancelled.set()
    token = claude_bridge._MCP_CALL_CANCEL_EVENT.set(cancelled)
    try:
        started = time.monotonic()
        answer = claude_bridge._call_relay_tool(tmp_path, "sys_session_list", {})
        elapsed = time.monotonic() - started
    finally:
        claude_bridge._MCP_CALL_CANCEL_EVENT.reset(token)
    assert answer["isError"] is True
    assert "cancelled before dispatch" in answer["content"][0]["text"]
    assert elapsed < 5.0
