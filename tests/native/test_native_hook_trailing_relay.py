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
            async def start_relay(session_id, *, explicit_bridge_dir, await_notify):  # type: ignore[no-untyped-def]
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
