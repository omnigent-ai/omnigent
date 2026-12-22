"""The model-facing sys_terminal tools reach only agent-owned terminals."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from omnigent.host.connect import _build_runner_env
from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec
from omnigent.inner.terminal import TerminalInstance
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.spec.types import AgentSpec
from omnigent.terminals.registry import TerminalRegistry
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.sys_terminal import (
    SysTerminalCloseTool,
    SysTerminalLaunchTool,
    SysTerminalListTool,
    SysTerminalReadTool,
    SysTerminalSendTool,
)

_CONVERSATION = "conv_origin"


async def _no_tmux_launch(self: TerminalInstance, *, cwd: Path | None = None) -> None:
    """Stand-in for spawning tmux: the tools' access checks are the subject, not tmux."""
    del cwd
    self.running = True


async def _alive(self: TerminalInstance) -> bool:
    return self.running


async def _no_tmux_close(self: TerminalInstance) -> None:
    self.running = False


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TerminalRegistry:
    monkeypatch.setattr(TerminalInstance, "launch", _no_tmux_launch)
    monkeypatch.setattr(TerminalInstance, "is_alive", _alive)
    monkeypatch.setattr(TerminalInstance, "close", _no_tmux_close)
    monkeypatch.delenv("OMNIGENT_SYS_TERMINAL_ALLOW_RUNNER_TERMINALS", raising=False)
    return TerminalRegistry()


def _launch(
    registry: TerminalRegistry, tmp_path: Path, name: str, key: str, **kwargs: bool
) -> TerminalInstance:
    spec = TerminalEnvSpec(os_env=OSEnvSpec(type="caller_process", cwd=str(tmp_path)))
    return asyncio.run(registry.launch(_CONVERSATION, name, key, spec, **kwargs))


def _ctx() -> ToolContext:
    return ToolContext(task_id="task", agent_id="agent", conversation_id=_CONVERSATION)


def _args(name: str, key: str, **extra: str) -> str:
    return json.dumps({"terminal": name, "session": key, **extra})


def test_runner_repl_pane_is_not_reachable_through_the_tools(
    registry: TerminalRegistry, tmp_path: Path
) -> None:
    # The runner launches the REPL pane without opting in, as every runner-owned pane does.
    repl = _launch(registry, tmp_path, "tui", "main")

    sent = json.loads(
        SysTerminalSendTool(registry).invoke(_args("tui", "main", text="!id"), _ctx())
    )
    read = json.loads(SysTerminalReadTool(registry).invoke(_args("tui", "main"), _ctx()))
    listed = json.loads(SysTerminalListTool(registry).invoke("", _ctx()))
    closed = json.loads(SysTerminalCloseTool(registry).invoke(_args("tui", "main"), _ctx()))

    assert "not found" in sent["error"]
    assert "not found" in read["error"]
    assert listed == []
    assert closed["status"] == "not_found"
    assert registry.get(_CONVERSATION, "tui", "main") is repl
    assert repl.running


def test_agent_launched_terminal_stays_reachable(
    registry: TerminalRegistry, tmp_path: Path
) -> None:
    _launch(registry, tmp_path, "bash", "s1", agent_accessible=True)

    listed = json.loads(SysTerminalListTool(registry).invoke("", _ctx()))
    closed = json.loads(SysTerminalCloseTool(registry).invoke(_args("bash", "s1"), _ctx()))

    assert [(entry["terminal"], entry["session"]) for entry in listed] == [("bash", "s1")]
    assert closed["status"] == "closed"


def test_operator_switch_restores_access_to_runner_terminals(
    registry: TerminalRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _launch(registry, tmp_path, "tui", "main")
    monkeypatch.setenv("OMNIGENT_SYS_TERMINAL_ALLOW_RUNNER_TERMINALS", "1")

    listed = json.loads(SysTerminalListTool(registry).invoke("", _ctx()))

    assert [(entry["terminal"], entry["session"]) for entry in listed] == [("tui", "main")]


def _spec(tmp_path: Path) -> TerminalEnvSpec:
    return TerminalEnvSpec(os_env=OSEnvSpec(type="caller_process", cwd=str(tmp_path)))


def test_declared_create_leaves_a_live_runner_pane_runner_owned(
    registry: TerminalRegistry, tmp_path: Path
) -> None:
    repl = _launch(registry, tmp_path, "tui", "main")
    resources = SessionResourceRegistry(terminal_registry=registry)

    # The REST create of a spec-declared terminal whose name collides with the REPL pane.
    asyncio.run(
        resources.launch_auxiliary_terminal(
            _CONVERSATION, "tui", "main", _spec(tmp_path), agent_accessible=True
        )
    )
    sent = json.loads(
        SysTerminalSendTool(registry).invoke(_args("tui", "main", text="!id"), _ctx())
    )

    assert registry.get(_CONVERSATION, "tui", "main") is repl
    assert not repl.agent_accessible
    assert "not found" in sent["error"]


def test_declared_create_of_a_new_key_is_agent_accessible(
    registry: TerminalRegistry, tmp_path: Path
) -> None:
    resources = SessionResourceRegistry(terminal_registry=registry)

    asyncio.run(
        resources.launch_auxiliary_terminal(
            _CONVERSATION, "bash", "s1", _spec(tmp_path), agent_accessible=True
        )
    )

    launched = registry.get(_CONVERSATION, "bash", "s1")
    assert launched is not None and launched.agent_accessible


def test_launch_refuses_a_runner_key_whose_pane_stopped(
    registry: TerminalRegistry, tmp_path: Path
) -> None:
    repl = _launch(registry, tmp_path, "tui", "main")
    repl.running = False
    agent_spec = AgentSpec(
        spec_version=1,
        os_env=OSEnvSpec(type="caller_process", cwd=str(tmp_path)),
        terminals={"tui": _spec(tmp_path)},
    )

    result = json.loads(
        SysTerminalLaunchTool(spec=agent_spec, registry=registry).invoke(
            _args("tui", "main"), _ctx()
        )
    )

    assert "held by the runner" in result["error"]
    assert registry.get(_CONVERSATION, "tui", "main") is repl


def test_close_of_an_unregistered_key_does_not_reach_the_registry(
    registry: TerminalRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    closes: list[tuple[str, str]] = []

    async def _record_close(*args: object, **kwargs: object) -> bool:
        closes.append((str(args[1]), str(args[2])))
        return True

    # A pane created between the lookup and the close must not be closed by key.
    monkeypatch.setattr(registry, "close", _record_close)

    closed = json.loads(SysTerminalCloseTool(registry).invoke(_args("tui", "main"), _ctx()))

    assert closed["status"] == "not_found"
    assert closes == []


def test_host_switch_reaches_spawned_runners() -> None:
    """The host filters a runner's env through an allowlist; the switch must pass it."""
    with patch("omnigent.onboarding.provider_config.load_config", return_value={}):
        env = _build_runner_env(
            {"OMNIGENT_SYS_TERMINAL_ALLOW_RUNNER_TERMINALS": "1"},
            server_url="https://omnigent.example.com",
            runner_id="runner_origin",
            binding_token="binding-token",
            workspace="/tmp/workspace",
            parent_pid=123,
        )

    assert env["OMNIGENT_SYS_TERMINAL_ALLOW_RUNNER_TERMINALS"] == "1"
