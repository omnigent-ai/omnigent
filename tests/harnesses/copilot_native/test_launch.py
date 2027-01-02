"""Unit tests for the copilot-native TUI launch path."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

import click
import httpx
import pytest

import omnigent.harnesses.copilot_native.main as main
from omnigent.harnesses.copilot_native.main import (
    LaunchedCopilotTerminal,
    PreparedCopilotTerminal,
)


class _Resp:
    def __init__(self, status_code: int = 200, body: object = None, text: str = "") -> None:
        self.status_code = status_code
        self._body = body
        self.text = text

    def json(self) -> object:
        return self._body


class _FakeClient:
    """Route-keyed fake for the daemon's httpx.AsyncClient surface."""

    def __init__(self) -> None:
        self.responses: dict[tuple[str, str], _Resp | list[_Resp]] = {}
        self.calls: list[tuple[str, str]] = []

    def _next(self, method: str, path: str) -> _Resp:
        self.calls.append((method, path))
        queued = self.responses.get((method, path))
        if isinstance(queued, list):
            return queued.pop(0)
        if queued is not None:
            return queued
        return _Resp(404, {"detail": "missing"})

    async def get(self, path: str, **kwargs: Any) -> _Resp:
        del kwargs
        return self._next("GET", path)

    async def post(self, path: str, **kwargs: Any) -> _Resp:
        del kwargs
        return self._next("POST", path)

    async def patch(self, path: str, **kwargs: Any) -> _Resp:
        del kwargs
        return self._next("PATCH", path)


# ---------------------------------------------------------------------------
# Executable resolution
# ---------------------------------------------------------------------------


def test_resolve_copilot_executable_env_override() -> None:
    assert (
        main.resolve_copilot_executable(
            env={main._COPILOT_PATH_ENV: " /opt/copilot "},
            which=lambda cmd: f"/resolved/{cmd.strip()}",
        )
        == "/resolved//opt/copilot"
    )
    assert (
        main.resolve_copilot_executable(env={}, which=lambda cmd: f"/bin/{cmd}") == "/bin/copilot"
    )
    with pytest.raises(click.ClickException, match="requires the 'copilot' CLI"):
        main.resolve_copilot_executable(
            env={main._COPILOT_PATH_ENV: "definitely-not-a-real-cli-xyz"},
            which=lambda cmd: None,
        )


# ---------------------------------------------------------------------------
# Preflight and spec helpers
# ---------------------------------------------------------------------------


def test_preflight_requires_tmux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main.shutil, "which", lambda name: None)
    with pytest.raises(click.ClickException, match="tmux was not found"):
        main._preflight_local_tools()


def test_update_startup_progress_noop_and_forward() -> None:
    main._update_startup_progress(None, "ignored")
    calls: list[str] = []
    progress = type("P", (), {"update": lambda self, msg: calls.append(msg)})()
    main._update_startup_progress(progress, "working")
    assert calls == ["working"]


def test_run_copilot_native_requires_server() -> None:
    with pytest.raises(click.ClickException, match="resolved Omnigent server URL"):
        main.run_copilot_native(server=None, session_id=None)


def test_run_copilot_native_drives_remote_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driven: dict[str, Any] = {}
    monkeypatch.setattr(main, "_preflight_local_tools", lambda: None)

    def fake_remote(base_url: str, spec_path: Path, **kwargs: Any) -> None:
        driven["base_url"] = base_url
        driven["spec"] = spec_path.read_text(encoding="utf-8")
        driven["kwargs"] = kwargs

    monkeypatch.setattr(main, "_run_with_remote_server", fake_remote)
    main.run_copilot_native(
        server="http://localhost:8080/",
        session_id="s-1",
        extra_args=["--provider", "echo"],
    )
    assert driven["base_url"] == "http://localhost:8080"
    assert driven["kwargs"]["session_id"] == "s-1"
    assert driven["kwargs"]["copilot_args"] == ("--provider", "echo")
    assert "copilot-native-ui" in driven["spec"]


# ---------------------------------------------------------------------------
# Session REST helpers
# ---------------------------------------------------------------------------


async def test_create_copilot_session() -> None:
    client = _FakeClient()
    client.responses[("POST", "/v1/sessions")] = _Resp(200, {"session_id": "s-9"})
    session_id = await main._create_copilot_session(
        client, b"bundle", terminal_launch_args=["--provider", "echo"]
    )
    assert session_id == "s-9"

    client.responses[("POST", "/v1/sessions")] = _Resp(500, text="boom")
    with pytest.raises(click.ClickException, match="creation failed"):
        await main._create_copilot_session(client, b"bundle")

    client.responses[("POST", "/v1/sessions")] = _Resp(200, {})
    with pytest.raises(click.ClickException, match="did not include session_id"):
        await main._create_copilot_session(client, b"bundle")


async def test_fetch_copilot_session() -> None:
    client = _FakeClient()
    path = "/v1/sessions/s-1"
    client.responses[("GET", path)] = _Resp(200, {"labels": {}})
    assert await main._fetch_copilot_session(client, "s-1") == {"labels": {}}

    client.responses[("GET", path)] = _Resp(404)
    with pytest.raises(click.ClickException, match="not found"):
        await main._fetch_copilot_session(client, "s-1")

    client.responses[("GET", path)] = _Resp(500, text="down")
    with pytest.raises(click.ClickException, match="Failed to fetch"):
        await main._fetch_copilot_session(client, "s-1")

    client.responses[("GET", path)] = _Resp(200, ["list"])
    with pytest.raises(click.ClickException, match="non-object"):
        await main._fetch_copilot_session(client, "s-1")


async def test_ensure_copilot_terminal_on_runner_error() -> None:
    client = _FakeClient()
    path = "/v1/sessions/s-1/resources/terminals"
    client.responses[("POST", path)] = _Resp(200)
    await main._ensure_copilot_terminal_on_runner(client, "s-1")
    client.responses[("POST", path)] = _Resp(500, text="nope")
    with pytest.raises(click.ClickException, match="terminal ensure failed"):
        await main._ensure_copilot_terminal_on_runner(client, "s-1")


# ---------------------------------------------------------------------------
# Terminal discovery and attach
# ---------------------------------------------------------------------------


async def test_find_running_copilot_terminal() -> None:
    client = _FakeClient()
    path = f"/v1/sessions/s-1/resources/terminals/{main.copilot_terminal_resource_id()}"
    client.responses[("GET", path)] = _Resp(404)
    assert await main._find_running_copilot_terminal(client, "s-1") is None

    client.responses[("GET", path)] = _Resp(409, {"detail": "session is not bound to a runner"})
    assert await main._find_running_copilot_terminal(client, "s-1") is None

    client.responses[("GET", path)] = _Resp(500, text="exploded")
    with pytest.raises(click.ClickException, match="Failed to fetch copilot terminal"):
        await main._find_running_copilot_terminal(client, "s-1")

    client.responses[("GET", path)] = _Resp(200, {"id": "t-1", "metadata": {"running": False}})
    assert await main._find_running_copilot_terminal(client, "s-1") is None

    client.responses[("GET", path)] = _Resp(
        200,
        {
            "id": "t-1",
            "metadata": {"tmux_socket": "/s.sock", "tmux_target": "copilot:0.0"},
        },
    )
    found = await main._find_running_copilot_terminal(client, "s-1")
    assert found is not None
    assert found.terminal_id == "t-1"
    assert found.tmux_socket == Path("/s.sock")
    assert found.tmux_target == "copilot:0.0"


def test_launched_copilot_terminal_from_payload_validation() -> None:
    with pytest.raises(click.ClickException, match="non-object"):
        main._launched_copilot_terminal_from_payload("nope")
    with pytest.raises(click.ClickException, match="did not include terminal id"):
        main._launched_copilot_terminal_from_payload({"metadata": {}})
    terminal = main._launched_copilot_terminal_from_payload({"id": "t-2"})
    assert terminal.terminal_id == "t-2"
    assert terminal.tmux_socket is None


async def test_wait_for_copilot_terminal_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    terminal = LaunchedCopilotTerminal("t-1", Path("/s"), "copilot:0.0")

    async def found(_client: Any, session_id: str) -> LaunchedCopilotTerminal:
        return terminal

    monkeypatch.setattr(main, "_find_running_copilot_terminal", found)
    assert await main._wait_for_copilot_terminal_ready(client, "s-1", timeout_s=0.1) is terminal

    async def never(_client: Any, session_id: str) -> None:
        return None

    monkeypatch.setattr(main, "_find_running_copilot_terminal", never)
    monkeypatch.setattr(main.asyncio, "sleep", lambda delay: _noop_sleep())
    with pytest.raises(click.ClickException, match="did not create the copilot terminal"):
        await main._wait_for_copilot_terminal_ready(client, "s-1", timeout_s=0.01)


async def _noop_sleep() -> None:
    return None


def test_direct_tmux_unavailable_reasons(tmp_path: Path) -> None:
    prepared = PreparedCopilotTerminal("s", "t", None, "copilot:0.0", False)
    assert "socket path" in (main._direct_tmux_unavailable_reason(prepared) or "")
    prepared = PreparedCopilotTerminal("s", "t", Path("/x"), None, False)
    assert "tmux target" in (main._direct_tmux_unavailable_reason(prepared) or "")
    prepared = PreparedCopilotTerminal("s", "t", tmp_path / "missing", "copilot:0.0", False)
    assert "not reachable" in (main._direct_tmux_unavailable_reason(prepared) or "")
    sock = tmp_path / "sock"
    sock.write_text("")
    prepared = PreparedCopilotTerminal("s", "t", sock, "copilot:0.0", False)
    reason = main._direct_tmux_unavailable_reason(prepared)
    assert reason is None or "tmux is not available" in reason


async def test_attach_terminal_resource_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepared = PreparedCopilotTerminal("s", "t", None, None, False)
    with pytest.raises(click.ClickException, match="requires direct tmux attach"):
        await main._attach_terminal_resource(prepared)

    sock = tmp_path / "sock"
    sock.write_text("")
    prepared = PreparedCopilotTerminal("s", "t", sock, "copilot:0.0", False)
    attached: list[tuple[Path, str]] = []

    async def fake_attach(socket_path: Path, target: str) -> None:
        attached.append((socket_path, target))

    monkeypatch.setattr(main, "_attach_direct_tmux", fake_attach)
    await main._attach_terminal_resource(prepared)
    assert attached == [(sock, "copilot:0.0")]


async def test_attach_direct_tmux_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: dict[str, Any] = {}

    async def fake_exec(*args: Any, **kwargs: Any) -> Any:
        recorded["args"] = args
        recorded["env"] = kwargs.get("env")

        class Proc:
            async def wait(self) -> int:
                return 0

        return Proc()

    monkeypatch.setattr(main.asyncio, "create_subprocess_exec", fake_exec)
    await main._attach_direct_tmux(tmp_path / "sock", "copilot:0.0")
    assert recorded["args"][0] == "tmux"
    assert "attach" in recorded["args"]


# ---------------------------------------------------------------------------
# Resume resolution
# ---------------------------------------------------------------------------


def test_resolve_session_id_for_resume_paths() -> None:
    headers = {"h": "v"}
    assert (
        main._resolve_session_id_for_resume(
            base_url="b", headers=headers, session_id="keep", resume_picker=False
        )
        == "keep"
    )
    assert (
        main._resolve_session_id_for_resume(
            base_url="b", headers=headers, session_id=None, resume_picker=False
        )
        is None
    )


def test_resolve_session_id_for_resume_picker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import omnigent_client

    class FakeSdkClient:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def __aenter__(self) -> FakeSdkClient:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

    picked: dict[str, Any] = {}

    async def fake_picker(client: Any, **kwargs: Any) -> str:
        picked.update(kwargs)
        return "conv-picked"

    monkeypatch.setattr(omnigent_client, "OmnigentClient", FakeSdkClient)
    monkeypatch.setattr(
        "omnigent.repl._resume_picker.pick_conversation_by_wrapper_label_from_sdk",
        fake_picker,
    )
    assert (
        main._resolve_session_id_for_resume(
            base_url="http://x", headers={}, session_id=None, resume_picker=True
        )
        == "conv-picked"
    )
    assert picked["agent_name"] == "copilot-native-ui"


# ---------------------------------------------------------------------------
# Remote server orchestration
# ---------------------------------------------------------------------------


def test_run_with_remote_server_connect_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main, "_resolve_session_id_for_resume", _raise_connect_error)
    with pytest.raises(click.ClickException, match="Could not reach"):
        main._run_with_remote_server(
            "http://dead",
            tmp_path / "spec.yaml",
            session_id=None,
            resume_picker=False,
            copilot_args=(),
        )


def _raise_connect_error(**kwargs: Any) -> None:
    raise httpx.ConnectError("refused")


def test_run_with_remote_server_cancelled_picker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main, "_resolve_session_id_for_resume", lambda **kwargs: None)
    # Picker dismissed → returns without launching anything.
    main._run_with_remote_server(
        "http://x",
        tmp_path / "spec.yaml",
        session_id=None,
        resume_picker=True,
        copilot_args=(),
    )


# ---------------------------------------------------------------------------
# Daemon-driven terminal preparation
# ---------------------------------------------------------------------------


def _patch_daemon_flow(monkeypatch: pytest.MonkeyPatch, client: _FakeClient) -> dict[str, Any]:
    """Stub out the daemon orchestration around the fake session client."""
    calls: dict[str, Any] = {}

    @contextlib.asynccontextmanager
    async def fake_open(*args: Any, **kwargs: Any):
        calls["open_args"] = args
        yield client

    async def fake_host_online(*args: Any, **kwargs: Any) -> None:
        calls["host_online"] = True

    async def fake_runner(*args: Any, **kwargs: Any) -> str:
        calls["runner"] = kwargs
        return "runner-1"

    async def fake_runner_online(*args: Any, **kwargs: Any) -> None:
        calls["runner_online"] = args[1] if len(args) > 1 else None

    async def fake_bind(*args: Any, **kwargs: Any) -> None:
        calls["bound"] = args[1:]

    async def fake_ensure(*args: Any, **kwargs: Any) -> None:
        calls["ensured"] = True

    async def fake_wait_terminal(*args: Any, **kwargs: Any) -> LaunchedCopilotTerminal:
        return LaunchedCopilotTerminal("t-1", Path("/s"), "copilot:0.0")

    monkeypatch.setattr(main, "open_daemon_client", fake_open)
    monkeypatch.setattr(main, "wait_for_host_online", fake_host_online)
    monkeypatch.setattr(main, "launch_or_reuse_daemon_runner", fake_runner)
    monkeypatch.setattr(main, "wait_for_runner_online", fake_runner_online)
    monkeypatch.setattr(main, "_bind_session_runner", fake_bind)
    monkeypatch.setattr(main, "_ensure_copilot_terminal_on_runner", fake_ensure)
    monkeypatch.setattr(main, "_wait_for_copilot_terminal_ready", fake_wait_terminal)
    return calls


async def test_prepare_terminal_creates_fresh_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    calls = _patch_daemon_flow(monkeypatch, client)

    async def fake_create(*args: Any, **kwargs: Any) -> str:
        calls["created_args"] = kwargs
        return "sess-new"

    monkeypatch.setattr(main, "_create_copilot_session", fake_create)
    prepared = await main._prepare_copilot_terminal_via_daemon(
        base_url="http://x",
        headers={},
        session_id=None,
        session_bundle=b"bundle",
        copilot_args=("--provider", "echo"),
        host_id="h-1",
        workspace="/ws",
    )
    assert prepared.session_id == "sess-new"
    assert prepared.reattached is False
    assert calls["created_args"]["terminal_launch_args"] == ["--provider", "echo"]
    assert calls["runner"]["fresh"] is True


async def test_prepare_terminal_requires_bundle_for_fresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    _patch_daemon_flow(monkeypatch, client)
    with pytest.raises(click.ClickException, match="requires a session bundle"):
        await main._prepare_copilot_terminal_via_daemon(
            base_url="http://x",
            headers={},
            session_id=None,
            session_bundle=None,
            copilot_args=(),
            host_id="h-1",
            workspace="/ws",
        )


async def test_prepare_terminal_rejects_foreign_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    client.responses[("GET", "/v1/sessions/s-1")] = _Resp(
        200, {"labels": {"omnigent.ui": "terminal"}}
    )
    _patch_daemon_flow(monkeypatch, client)
    with pytest.raises(click.ClickException, match="not a copilot-native session"):
        await main._prepare_copilot_terminal_via_daemon(
            base_url="http://x",
            headers={},
            session_id="s-1",
            session_bundle=None,
            copilot_args=(),
            host_id="h-1",
            workspace="/ws",
        )


async def test_prepare_terminal_reattaches_running_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    client.responses[("GET", "/v1/sessions/s-1")] = _Resp(
        200, {"labels": {main._WRAPPER_LABEL_KEY: main._WRAPPER_LABEL_VALUE}}
    )
    calls = _patch_daemon_flow(monkeypatch, client)

    existing = LaunchedCopilotTerminal("t-9", Path("/s"), "copilot:0.0")

    async def fake_find(*args: Any, **kwargs: Any) -> LaunchedCopilotTerminal:
        return existing

    monkeypatch.setattr(main, "_find_running_copilot_terminal", fake_find)
    prepared = await main._prepare_copilot_terminal_via_daemon(
        base_url="http://x",
        headers={},
        session_id="s-1",
        session_bundle=None,
        copilot_args=("--provider", "echo"),
        host_id="h-1",
        workspace="/ws",
    )
    assert prepared.reattached is True
    assert prepared.terminal_id == "t-9"
    assert calls.get("runner") is None


async def test_prepare_terminal_cold_resume_updates_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    client.responses[("GET", "/v1/sessions/s-1")] = _Resp(
        200, {"labels": {main._WRAPPER_LABEL_KEY: main._WRAPPER_LABEL_VALUE}}
    )
    client.responses[("PATCH", "/v1/sessions/s-1")] = _Resp(200)
    calls = _patch_daemon_flow(monkeypatch, client)

    async def fake_find(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(main, "_find_running_copilot_terminal", fake_find)
    prepared = await main._prepare_copilot_terminal_via_daemon(
        base_url="http://x",
        headers={},
        session_id="s-1",
        session_bundle=None,
        copilot_args=("--provider", "echo"),
        host_id="h-1",
        workspace="/ws",
    )
    assert prepared.cold_resumed is True
    assert ("PATCH", "/v1/sessions/s-1") in client.calls
    assert calls["runner"]["fresh"] is False


async def test_prepare_terminal_patch_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    client.responses[("GET", "/v1/sessions/s-1")] = _Resp(
        200, {"labels": {main._WRAPPER_LABEL_KEY: main._WRAPPER_LABEL_VALUE}}
    )
    client.responses[("PATCH", "/v1/sessions/s-1")] = _Resp(500, text="bad")
    _patch_daemon_flow(monkeypatch, client)

    async def fake_find(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(main, "_find_running_copilot_terminal", fake_find)
    with pytest.raises(click.ClickException, match="launch config update failed"):
        await main._prepare_copilot_terminal_via_daemon(
            base_url="http://x",
            headers={},
            session_id="s-1",
            session_bundle=None,
            copilot_args=("--x",),
            host_id="h-1",
            workspace="/ws",
        )


def test_model_effort_args_add_the_sessions_picks() -> None:
    assert main.copilot_model_effort_args(
        ["--yolo"], model="claude-opus-5", reasoning_effort="max"
    ) == ["--model", "claude-opus-5", "--reasoning-effort", "max"]
    assert main.copilot_model_effort_args([], model=None, reasoning_effort=None) == []


@pytest.mark.parametrize(
    "launch_args",
    [
        ["--model", "gpt-5-mini", "--effort", "low"],
        ["--model=gpt-5-mini", "--reasoning-effort=low"],
    ],
)
def test_model_effort_args_defer_to_the_users_own_flags(launch_args: list[str]) -> None:
    assert (
        main.copilot_model_effort_args(launch_args, model="claude-opus-5", reasoning_effort="high")
        == []
    )


def test_model_effort_args_drop_an_effort_the_cli_rejects() -> None:
    assert main.copilot_model_effort_args([], model=None, reasoning_effort="ultra") == []
