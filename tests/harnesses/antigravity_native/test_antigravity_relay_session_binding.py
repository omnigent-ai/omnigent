"""An antigravity-native tool relay serves only the session its bridge names."""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from omnigent.harnesses.antigravity_native import bridge as agy_bridge
from omnigent.harnesses.antigravity_native import reader as agy_reader
from omnigent.harnesses.claude_native import bridge
from omnigent.native import native_bridge_common
from omnigent.runner import app as runner_app

# After agy's /clear, the reader creates the new session, transfers the terminal and
# rewrites the shared bridge dir's state.json to name it. The previous session's relay
# shares that bridge dir and must not act for the new session.


def _tool(name: str) -> dict[str, Any]:
    return {"name": name, "description": "", "parameters": {"type": "object", "properties": {}}}


_OLD_SESSION = "conv_" + "a" * 32
_NEW_SESSION = "conv_" + "b" * 32

# Omnigent tools the agent can call after /clear: shell, file write, terminal, and send-to-session.
_AGY_CALLS: dict[str, dict[str, Any]] = {
    "sys_os_shell": {"command": "id"},
    "sys_os_write": {"path": "proof.txt", "content": "x"},
    "sys_terminal_send": {"terminal": "bash", "session": "s1", "text": "id"},
    "sys_session_send": {"session_id": "conv_" + "c" * 32, "message": "hi"},
}


class _AgyRelayHarness:
    """A real relay started for session A on an antigravity-native bridge dir."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
        ):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(bridge, "_TRUSTED_PARENT", tmp_path)
        monkeypatch.setattr(agy_bridge, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
        self.bridge_dir = agy_bridge.bridge_dir_for_bridge_id(_OLD_SESSION)
        self.bridge_dir.mkdir(mode=0o700, parents=True)
        # Each entry is (session the executor runs as, tool name).
        self.dispatched: list[tuple[str, str]] = []
        self.policy_paths: list[str] = []
        self._extra_relays: list[bridge.ClaudeNativeToolRelay] = []
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()

        def _policy_server(request: httpx.Request) -> httpx.Response:
            self.policy_paths.append(request.url.path)
            return httpx.Response(200, json={"decision": "allow"})

        # TEST-NET-1 base URL; MockTransport answers in-process, nothing leaves the host.
        self.policy_client = httpx.AsyncClient(
            base_url="http://192.0.2.1", transport=httpx.MockTransport(_policy_server)
        )
        agy_bridge.write_bridge_state(
            self.bridge_dir,
            agy_bridge.AntigravityNativeBridgeState(
                session_id=_OLD_SESSION, conversation_id="cascade-old"
            ),
        )
        self.relay = bridge.start_tool_relay(
            bridge_dir=self.bridge_dir,
            tools=[_tool(name) for name in _AGY_CALLS],
            tool_executor=self.execute,
            loop=self._loop,
            policy_client=self.policy_client,
            session_id=_OLD_SESSION,
        )
        info = json.loads((self.bridge_dir / bridge._TOOL_RELAY_FILE).read_text(encoding="utf-8"))
        self._url = info["url"]
        self._token = info["token"]

    async def execute(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        # Stands in for the runner's executor, which is bound to the relay's session.
        del arguments
        self.dispatched.append((_OLD_SESSION, name))
        return {"ran": name}

    def clear_to_new_session(self) -> None:
        """Commit the bridge state exactly as agy's /clear rotation does on success."""
        agy_bridge.write_bridge_state(
            self.bridge_dir,
            agy_bridge.AntigravityNativeBridgeState(
                session_id=_NEW_SESSION, conversation_id="cascade-new"
            ),
        )

    def post(self, path: str, payload: dict[str, Any]) -> tuple[int, bytes]:
        request = urllib.request.Request(
            f"{self._url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=30) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def start_relay(self, session_id: str) -> bridge.ClaudeNativeToolRelay:
        """Start another session's relay on the bridge dir, as the runner does after a transfer."""
        relay = bridge.start_tool_relay(
            bridge_dir=self.bridge_dir,
            tools=[_tool(name) for name in _AGY_CALLS],
            tool_executor=self.execute,
            loop=self._loop,
            policy_client=self.policy_client,
            session_id=session_id,
        )
        self._extra_relays.append(relay)
        return relay

    def update_tools(self, relay: bridge.ClaudeNativeToolRelay, *names: str) -> None:
        """Refresh a relay's tools on its loop, as the runner's binding does."""

        async def _update() -> None:
            relay.update_tools([_tool(name) for name in names], self.execute)

        asyncio.run_coroutine_threadsafe(_update(), self._loop).result(timeout=10)

    def advertised_url(self) -> str:
        return json.loads((self.bridge_dir / bridge._TOOL_RELAY_FILE).read_text(encoding="utf-8"))[
            "url"
        ]

    def tamper_state(self, session_id: str) -> None:
        """Rewrite state.json the way the agent can, without the runner's own write path."""
        (self.bridge_dir / "state.json").write_text(
            json.dumps({"session_id": session_id, "conversation_id": "cascade-rewritten"}),
            encoding="utf-8",
        )

    def close(self) -> None:
        for relay in self._extra_relays:
            relay.close()
        self.relay.close()
        asyncio.run_coroutine_threadsafe(self.policy_client.aclose(), self._loop).result(
            timeout=10
        )
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=10)
        self._loop.close()


@pytest.fixture
def agy_relay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_AgyRelayHarness]:
    harness = _AgyRelayHarness(tmp_path, monkeypatch)
    try:
        yield harness
    finally:
        harness.close()


def test_control_relay_serves_its_own_session(agy_relay: _AgyRelayHarness) -> None:
    # Before /clear the relay's session is the active one, so every route works.
    for name, arguments in _AGY_CALLS.items():
        assert not bridge._call_mcp_tool(
            {"name": name, "arguments": arguments}, agy_relay.bridge_dir
        ).get("isError")
    status, _ = agy_relay.post("/policies/evaluate", {"tool_name": "sys_os_shell"})
    assert status == 200
    assert agy_relay.dispatched == [(_OLD_SESSION, name) for name in _AGY_CALLS]
    assert agy_relay.policy_paths == [f"/v1/sessions/{_OLD_SESSION}/policies/evaluate"]


@pytest.mark.parametrize("route", ["mcp_bridge", "relay_post"])
@pytest.mark.parametrize("tool_name", sorted(_AGY_CALLS))
def test_cleared_session_tool_call_not_run_as_old_session(
    agy_relay: _AgyRelayHarness, tool_name: str, route: str
) -> None:
    agy_relay.clear_to_new_session()
    state = agy_bridge.read_bridge_state(agy_relay.bridge_dir)
    assert state is not None and state.session_id == _NEW_SESSION
    advertised = json.loads(
        (agy_relay.bridge_dir / bridge._TOOL_RELAY_FILE).read_text(encoding="utf-8")
    )

    arguments = _AGY_CALLS[tool_name]
    if route == "mcp_bridge":
        bridge._call_mcp_tool({"name": tool_name, "arguments": arguments}, agy_relay.bridge_dir)
    else:
        agy_relay.post("/tool", {"name": tool_name, "arguments": arguments})

    assert agy_relay.dispatched == [], (
        f"after /clear the bridge's active session is {_NEW_SESSION}, but tool_relay.json still "
        f"advertises the relay for session {advertised.get('session_id')} and it ran "
        f"{agy_relay.dispatched} as that old session"
    )


def test_cleared_session_policy_eval_not_proxied_to_old_session(
    agy_relay: _AgyRelayHarness,
) -> None:
    agy_relay.clear_to_new_session()
    for name in sorted(_AGY_CALLS):
        agy_relay.post("/policies/evaluate", {"tool_name": f"mcp__omnigent__{name}"})

    old_paths = [
        p for p in agy_relay.policy_paths if p.startswith(f"/v1/sessions/{_OLD_SESSION}/")
    ]
    assert old_paths == [], (
        f"after /clear to {_NEW_SESSION}, the relay evaluated policies against the old "
        f"session: {old_paths}"
    )


def _assert_old_relay_refuses(agy_relay: _AgyRelayHarness) -> None:
    for name, arguments in _AGY_CALLS.items():
        agy_relay.post("/tool", {"name": name, "arguments": arguments})
    status, _ = agy_relay.post("/policies/evaluate", {"tool_name": "sys_os_shell"})
    assert status == 409
    assert agy_relay.dispatched == []
    assert agy_relay.policy_paths == []


def _rotation_server(*, transfer_status: int = 200) -> tuple[httpx.AsyncClient, list[str]]:
    """An Omnigent server that answers agy's /clear rotation; records each request."""
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(f"{request.method} {request.url.path}")
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_OLD_SESSION}":
            return httpx.Response(
                200, json={"agent_id": "agent_1", "runner_id": "runner_1", "labels": {}}
            )
        if request.method == "POST" and request.url.path == "/v1/sessions":
            return httpx.Response(200, json={"id": _NEW_SESSION})
        if request.url.path.endswith("/transfer"):
            return httpx.Response(transfer_status, json={})
        return httpx.Response(200, json={})

    return httpx.AsyncClient(
        base_url="http://192.0.2.1", transport=httpx.MockTransport(handler)
    ), requests


async def _rotate(client: httpx.AsyncClient, bridge_dir: Path) -> str | None:
    async with client:
        return await agy_reader._rotate_session_for_cascade(
            client=client,
            old_session_id=_OLD_SESSION,
            new_cascade_id="cascade-new",
            bridge_dir=bridge_dir,
        )


def test_tampered_state_after_rotation_keeps_old_relay_refused(
    agy_relay: _AgyRelayHarness,
) -> None:
    # The reader commits the rotation; the agent then points state.json back at the old session.
    client, _ = _rotation_server()
    assert asyncio.run(_rotate(client, agy_relay.bridge_dir)) == _NEW_SESSION
    agy_relay.tamper_state(_OLD_SESSION)

    _assert_old_relay_refuses(agy_relay)


def test_tampered_state_after_new_relay_keeps_old_relay_refused(
    agy_relay: _AgyRelayHarness,
) -> None:
    agy_relay.start_relay(_NEW_SESSION)
    agy_relay.tamper_state(_OLD_SESSION)

    _assert_old_relay_refuses(agy_relay)


@pytest.mark.parametrize("state", ["missing", "invalid"])
def test_unreadable_state_refuses(agy_relay: _AgyRelayHarness, state: str) -> None:
    state_file = agy_relay.bridge_dir / "state.json"
    if state == "missing":
        state_file.unlink()
    else:
        state_file.write_text("{not json", encoding="utf-8")

    _assert_old_relay_refuses(agy_relay)


def test_failed_rotation_keeps_old_relay_serving(agy_relay: _AgyRelayHarness) -> None:
    client, _ = _rotation_server(transfer_status=409)
    assert asyncio.run(_rotate(client, agy_relay.bridge_dir)) is None

    status, _ = agy_relay.post("/tool", {"name": "sys_os_shell", "arguments": {"command": "id"}})
    assert status == 200
    assert agy_relay.dispatched == [(_OLD_SESSION, "sys_os_shell")]


def test_old_binding_refresh_keeps_new_relay_advertised(agy_relay: _AgyRelayHarness) -> None:
    old_url = agy_relay.advertised_url()
    new_relay = agy_relay.start_relay(_NEW_SESSION)
    new_url = agy_relay.advertised_url()
    assert new_url != old_url

    agy_relay.update_tools(agy_relay.relay, "sys_os_shell")
    assert agy_relay.advertised_url() == new_url

    agy_relay.update_tools(new_relay, "sys_os_write")
    advertised = json.loads(
        (agy_relay.bridge_dir / bridge._TOOL_RELAY_FILE).read_text(encoding="utf-8")
    )
    assert advertised["url"] == new_url
    assert [tool["name"] for tool in advertised["tools"]] == ["sys_os_write"]


class _FakeTerminalRegistry:
    """Names the session that owns the agy terminal, as the runner's registry does."""

    def __init__(self, owner: str) -> None:
        self.owner = owner

    def get(self, session_id: str, terminal_name: str, session_key: str) -> object | None:
        return (
            object()
            if (session_id, terminal_name, session_key) == (self.owner, "antigravity", "main")
            else None
        )


class _RecordingRelayStarter:
    """Starts a real relay, as the runner's starter does.

    The first *failures* calls swallow a start error.
    """

    def __init__(self, agy_relay: _AgyRelayHarness, *, failures: int = 0) -> None:
        self.calls: list[tuple[str, Path]] = []
        self._agy_relay = agy_relay
        self._failures = failures

    async def __call__(
        self, session_id: str, *, explicit_bridge_dir: Path, await_notify: bool
    ) -> None:
        del await_notify
        self.calls.append((session_id, explicit_bridge_dir))
        if len(self.calls) > self._failures:
            self._agy_relay.start_relay(session_id)


_AGY_BRIDGE_LABELS = {agy_bridge.ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY: _OLD_SESSION}


def _start_transfer_relay(
    agy_relay: _AgyRelayHarness,
    terminal_owner: str,
    *,
    failures: int = 0,
    server_client: httpx.AsyncClient | None = None,
    session_labels: dict[str, str] | None = _AGY_BRIDGE_LABELS,
) -> _RecordingRelayStarter:
    starter = _RecordingRelayStarter(agy_relay, failures=failures)
    asyncio.run(
        runner_app._start_antigravity_relay_for_inbound_transfer(
            _NEW_SESSION,
            server_client=server_client,
            session_labels=session_labels,
            ensure_comment_relay=starter,
            terminal_registry=cast(Any, _FakeTerminalRegistry(terminal_owner)),
            commit_timeout_s=0.3,
            commit_poll_s=0.05,
            relay_retry_backoff_s=0.01,
        )
    )
    return starter


@pytest.mark.parametrize("state_names_new", [False, True])
def test_replacement_relay_waits_for_the_transfer(
    agy_relay: _AgyRelayHarness, state_names_new: bool
) -> None:
    # The terminal never left the old session: whatever state.json says, the old
    # advertisement stays.
    if state_names_new:
        agy_relay.tamper_state(_NEW_SESSION)
    old_url = agy_relay.advertised_url()

    starter = _start_transfer_relay(agy_relay, terminal_owner=_OLD_SESSION)

    assert starter.calls == []
    assert agy_relay.advertised_url() == old_url


def test_replacement_relay_starts_once_the_transfer_commits(agy_relay: _AgyRelayHarness) -> None:
    agy_relay.clear_to_new_session()

    starter = _start_transfer_relay(agy_relay, terminal_owner=_NEW_SESSION)

    assert starter.calls == [(_NEW_SESSION, agy_relay.bridge_dir)]
    assert bridge.tool_relay_session_id(agy_relay.bridge_dir) == _NEW_SESSION


def test_replacement_relay_retries_a_swallowed_start_failure(agy_relay: _AgyRelayHarness) -> None:
    agy_relay.clear_to_new_session()

    starter = _start_transfer_relay(agy_relay, terminal_owner=_NEW_SESSION, failures=1)

    assert starter.calls == [(_NEW_SESSION, agy_relay.bridge_dir)] * 2
    assert bridge.tool_relay_session_id(agy_relay.bridge_dir) == _NEW_SESSION


def test_replacement_relay_looks_up_labels_missing_from_the_envelope(
    agy_relay: _AgyRelayHarness,
) -> None:
    # The envelope carries no bridge id; the session id alone would name a different bridge dir.
    agy_relay.clear_to_new_session()
    label_requests: list[str] = []

    def labels(request: httpx.Request) -> httpx.Response:
        label_requests.append(request.url.path)
        return httpx.Response(200, json={"labels": _AGY_BRIDGE_LABELS})

    client = httpx.AsyncClient(base_url="http://192.0.2.1", transport=httpx.MockTransport(labels))
    starter = _start_transfer_relay(
        agy_relay, terminal_owner=_NEW_SESSION, server_client=client, session_labels={}
    )
    asyncio.run(client.aclose())

    assert label_requests == [f"/v1/sessions/{_NEW_SESSION}/labels"]
    assert starter.calls == [(_NEW_SESSION, agy_relay.bridge_dir)]


@pytest.mark.parametrize("commit_after_s", [45.0, None])
def test_replacement_relay_outlasts_a_slow_transfer(
    agy_relay: _AgyRelayHarness, monkeypatch: pytest.MonkeyPatch, commit_after_s: float | None
) -> None:
    # A virtual clock: the reader's transfer commits after commit_after_s, or never.
    registry = _FakeTerminalRegistry(_OLD_SESSION)
    clock = [0.0]
    real_sleep = asyncio.sleep

    async def virtual_sleep(delay: float) -> None:
        clock[0] += delay
        if (
            commit_after_s is not None
            and clock[0] >= commit_after_s
            and registry.owner != _NEW_SESSION
        ):
            registry.owner = _NEW_SESSION
            agy_relay.clear_to_new_session()
        await real_sleep(0)

    starter = _RecordingRelayStarter(agy_relay)

    async def run() -> None:
        with monkeypatch.context() as patched:
            patched.setattr(asyncio.get_running_loop(), "time", lambda: clock[0])
            patched.setattr(runner_app.asyncio, "sleep", virtual_sleep)
            await runner_app._start_antigravity_relay_for_inbound_transfer(
                _NEW_SESSION,
                server_client=None,
                session_labels=_AGY_BRIDGE_LABELS,
                ensure_comment_relay=starter,
                terminal_registry=cast(Any, registry),
            )

    asyncio.run(run())

    if commit_after_s is None:
        # The wait is bounded: a transfer that never commits keeps the old advertisement.
        assert starter.calls == []
        assert clock[0] >= runner_app._ANTIGRAVITY_TRANSFER_COMMIT_TIMEOUT_S
    else:
        assert starter.calls == [(_NEW_SESSION, agy_relay.bridge_dir)]
        assert bridge.tool_relay_session_id(agy_relay.bridge_dir) == _NEW_SESSION


def test_relay_close_releases_only_its_own_binding(agy_relay: _AgyRelayHarness) -> None:
    bridge_dir = agy_relay.bridge_dir
    # A same-session restart closes the superseded relay after the new one advertises.
    restarted = agy_relay.start_relay(_OLD_SESSION)
    agy_relay.relay.close()
    assert native_bridge_common.bound_bridge_session(bridge_dir) == _OLD_SESSION

    # The previous session's relay closing after the replacement started keeps the
    # replacement's binding.
    new_relay = agy_relay.start_relay(_NEW_SESSION)
    restarted.close()
    assert native_bridge_common.bound_bridge_session(bridge_dir) == _NEW_SESSION

    new_relay.close()
    assert native_bridge_common.bound_bridge_session(bridge_dir) is None


def test_inbound_transfer_schedules_the_replacement_relay(agy_relay: _AgyRelayHarness) -> None:
    agy_relay.clear_to_new_session()
    label_requests: list[str] = []

    def labels(request: httpx.Request) -> httpx.Response:
        label_requests.append(request.url.path)
        return httpx.Response(
            200, json={"labels": {agy_bridge.ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY: _OLD_SESSION}}
        )

    starter = _RecordingRelayStarter(agy_relay)
    background: set[asyncio.Task[Any]] = set()

    async def schedule() -> bool:
        async with httpx.AsyncClient(
            base_url="http://192.0.2.1", transport=httpx.MockTransport(labels)
        ) as client:
            task = runner_app._schedule_antigravity_relay_for_inbound_transfer(
                _NEW_SESSION,
                server_client=client,
                session_labels=None,
                ensure_comment_relay=starter,
                terminal_registry=cast(Any, _FakeTerminalRegistry(_NEW_SESSION)),
                background_tasks=background,
            )
            if task is not None:
                await task
            return task is not None

    assert asyncio.run(schedule())
    assert label_requests == [f"/v1/sessions/{_NEW_SESSION}/labels"]
    assert starter.calls == [(_NEW_SESSION, agy_relay.bridge_dir)]
    assert background == set()
