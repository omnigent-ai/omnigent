"""Each native launch adds the server's startup instructions once, then confirms them.

The fetch and the confirmation never raise: an older server, an error or a slow answer
launches without the text, and a lost confirmation only means the next message repeats it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.entities.session_resources import SessionResourceView
from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.runner import session_instructions
from omnigent.runner.app import _PiNativeLaunchConfig
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.native import orchestration
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runner.session_instructions import StartupInstructions
from omnigent.runtime.instructions_notice import (
    STARTUP_INSTRUCTIONS_CONFIRM_PATH,
    STARTUP_INSTRUCTIONS_PATH,
)
from omnigent.runtime.prompt import WORKSPACE_IMAGE_INSTRUCTION
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests.runner.test_app_sessions_native_terminals_autocreate import (
    _no_op_forwarder,
    _stub_devin_launch,
)

TEXT = "SESSION INSTRUCTIONS"
DIGEST = "d" * 64
SESSION = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"


class _Written(Exception):
    """Stops a launch once it has written its instructions."""


@pytest.fixture(autouse=True)
def _real_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        orchestration,
        "session_startup_instructions",
        session_instructions.session_startup_instructions,
    )


class _Server:
    """Answers the startup routes, and anything else with an empty session snapshot."""

    def __init__(
        self,
        answer: Callable[[], httpx.Response] | None = None,
        snapshot: dict[str, Any] | None = None,
    ) -> None:
        self.answer = answer or (
            lambda: httpx.Response(200, json={"instructions": TEXT, "digest": DIGEST})
        )
        self.snapshot = snapshot or {"labels": {}}
        self.fetches: list[httpx.Request] = []
        self.confirms: list[dict[str, Any]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == STARTUP_INSTRUCTIONS_PATH:
            self.fetches.append(request)
            return self.answer()
        if request.url.path == STARTUP_INSTRUCTIONS_CONFIRM_PATH:
            self.confirms.append(json.loads(request.content))
            return httpx.Response(200, json={"recorded": True})
        return httpx.Response(200, json=self.snapshot)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url="http://server.test", transport=httpx.MockTransport(self.handle)
        )

    def delivered_once(self) -> bool:
        return len(self.fetches) == 1 and self.confirms == [{"digest": DIGEST}]


async def test_the_fetch_names_the_session_and_returns_the_text_and_digest() -> None:
    server = _Server()
    async with server.client() as client:
        got = await session_instructions.session_startup_instructions(client, SESSION)
    assert got == StartupInstructions(TEXT, DIGEST)
    [request] = server.fetches
    assert request.method == "POST" and request.headers[ORCHESTRATION_SOURCE_HEADER] == SESSION


def _times_out() -> httpx.Response:
    raise httpx.ReadTimeout("slow server")


@pytest.mark.parametrize(
    "answer",
    [
        lambda: httpx.Response(404, json={"detail": "Not Found"}),
        lambda: httpx.Response(500),
        lambda: httpx.Response(200, text="not json"),
        lambda: httpx.Response(200, json={"instructions": TEXT}),
        _times_out,
    ],
    ids=["older-server", "error", "not-json", "no-digest", "timed-out"],
)
async def test_a_failed_fetch_launches_without_the_text_and_confirms_nothing(
    answer: Callable[[], httpx.Response], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_memory(*_args: object, workspace: object = None) -> None:
        return None

    monkeypatch.setattr(orchestration, "memory_startup_guidance", no_memory)
    spec = AgentSpec(spec_version=1, name="agent", executor=ExecutorSpec(), instructions="Hi.")
    server = _Server(answer)
    async with server.client() as client:
        text = await orchestration._native_startup_instructions(spec, client, SESSION)
    assert text == f"Hi.\n\n{WORKSPACE_IMAGE_INSTRUCTION}" and server.confirms == []
    assert await session_instructions.session_startup_instructions(None, SESSION) is None


async def test_the_shared_composer_adds_them_last_then_confirms_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def memory(*_args: object, workspace: object = None) -> str:
        return "MEMORY"

    monkeypatch.setattr(orchestration, "memory_startup_guidance", memory)
    spec = AgentSpec(spec_version=1, name="agent", executor=ExecutorSpec(), instructions="Hi.")
    server = _Server()
    async with server.client() as client:
        text = await orchestration._native_startup_instructions(spec, client, SESSION, "NOTE")
    assert text == f"Hi.\n\n{WORKSPACE_IMAGE_INSTRUCTION}\n\nNOTE\n\nMEMORY\n\n{TEXT}"
    assert server.delivered_once()


async def test_a_lost_confirmation_still_launches_with_the_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _Server()

    def refuse(request: httpx.Request) -> httpx.Response:
        if request.url.path == STARTUP_INSTRUCTIONS_CONFIRM_PATH:
            raise httpx.ConnectError("gone")
        return server.handle(request)

    client = httpx.AsyncClient(
        base_url="http://server.test", transport=httpx.MockTransport(refuse)
    )
    async with client:
        text = await orchestration._native_startup_instructions(None, client, SESSION)
    assert text.endswith(f"\n\n{TEXT}") and len(server.fetches) == 1


async def test_a_claude_launch_carries_them_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder", _no_op_forwarder
    )
    captured: dict[str, Any] = {}

    class Registry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(self, *, session_id: str, spec: Any, **_: Any) -> Any:
            captured["args"] = spec.args
            return SessionResourceView(
                id="terminal_claude_main",
                type="terminal",
                session_id=session_id,
                name="claude:main",
                metadata={"terminal_name": "claude", "running": True},
            )

    spec = AgentSpec(
        spec_version=1,
        name="claude-agent",
        instructions="Be careful.",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
    )
    server = _Server()
    async with server.client() as client:
        await orchestration._auto_create_claude_terminal(
            SESSION, Registry(), lambda *_args: None, server_client=client, agent_spec=spec
        )
    args = captured["args"]
    prompt = args[args.index("--append-system-prompt") + 1]
    assert prompt == f"Be careful.\n\n{WORKSPACE_IMAGE_INSTRUCTION}\n\n{TEXT}"
    assert " ".join(args).count(TEXT) == 1 and server.delivered_once()


def _launch_config(workspace: Path) -> Callable[..., Any]:
    async def launch_config(**_kwargs: Any) -> _PiNativeLaunchConfig:
        return _PiNativeLaunchConfig(
            workspace=workspace,
            server_url="http://127.0.0.1:8000",
            terminal_launch_args=None,
            external_session_id=None,
        )

    return launch_config


async def test_a_devin_launch_carries_them_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.devin_native import bridge

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda **_kwargs: None)
    _stub_devin_launch(tmp_path, monkeypatch)
    monkeypatch.setattr(orchestration, "_pi_native_launch_config", _launch_config(workspace))

    class Registry(SessionResourceRegistry):
        async def launch_required_terminal(self, **_kwargs: Any) -> SessionResourceView:
            raise _Written

    spec = AgentSpec(spec_version=1, name="devin", executor=ExecutorSpec())
    server = _Server()
    async with server.client() as client:
        with pytest.raises(_Written):
            await orchestration._auto_create_devin_terminal(
                SESSION, Registry(), lambda *_args: None, server_client=client, agent_spec=spec
            )
    preamble = bridge.read_agent_instructions_preamble(bridge.bridge_dir_for_session_id(SESSION))
    assert preamble == f"{WORKSPACE_IMAGE_INSTRUCTION}\n\n{TEXT}" and server.delivered_once()


def _capture_write(monkeypatch: pytest.MonkeyPatch, module: str) -> list[str]:
    """Stop the launch where it writes its instructions, keeping the text."""
    written: list[str] = []

    def write(_bridge_dir: Path, text: str) -> None:
        written.append(text)
        raise _Written

    monkeypatch.setattr(f"{module}.write_agent_instructions", write)
    return written


async def test_a_pi_launch_carries_them_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import omnigent.harnesses.pi_native.bridge as pi_bridge
    import omnigent.harnesses.pi_native.main as pi_main

    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", tmp_path / "pi-bridge")
    monkeypatch.setattr(pi_main, "resolve_pi_executable", lambda: "pi")
    monkeypatch.setattr(pi_main, "pi_version", lambda _command: None)
    monkeypatch.setattr(orchestration, "_pi_native_launch_config", _launch_config(tmp_path))
    written = _capture_write(monkeypatch, "omnigent.harnesses.pi_native.bridge")

    server = _Server()
    async with server.client() as client:
        with pytest.raises(_Written):
            await orchestration._auto_create_pi_terminal(
                SESSION, SessionResourceRegistry(), lambda *_args: None, server_client=client
            )
    assert written == [f"{WORKSPACE_IMAGE_INSTRUCTION}\n\n{TEXT}"] and server.delivered_once()


@pytest.mark.parametrize("write_fails", [False, True], ids=["written", "write-failed"])
async def test_an_antigravity_launch_confirms_only_a_rule_it_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write_fails: bool
) -> None:
    """A rule write that fails still launches, on the previous rule, so nothing is confirmed."""
    from omnigent.harnesses.antigravity_native import bridge

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://server.invalid")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.launch.build_agy_launch",
        lambda **_kwargs: (["agy"], {}),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.gateway.wrap_agy_gateway_launch",
        lambda argv, _env: argv,
    )
    written: list[str] = []

    def write(_bridge_dir: Path, text: str) -> None:
        if write_fails:
            raise OSError("read-only rules")
        written.append(text)

    monkeypatch.setattr(bridge, "write_agent_instructions", write)

    class Registry(SessionResourceRegistry):
        async def launch_required_terminal(self, **_kwargs: Any) -> SessionResourceView:
            raise _Written

    labels = {bridge.ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY: "startup-bridge"}
    server = _Server(snapshot={"workspace": str(workspace), "labels": labels})
    async with server.client() as client:
        with pytest.raises(_Written):
            await orchestration._auto_create_antigravity_terminal(
                SESSION, Registry(), lambda *_args: None, server_client=client
            )
    if write_fails:
        assert written == [] and len(server.fetches) == 1 and server.confirms == []
    else:
        assert written == [f"{WORKSPACE_IMAGE_INSTRUCTION}\n\n{TEXT}"] and server.delivered_once()
