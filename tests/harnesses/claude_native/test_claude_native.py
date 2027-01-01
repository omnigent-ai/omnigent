"""Tests for the native Claude Code terminal wrapper helpers."""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import importlib.metadata
import io
import json
import logging
import os
import queue
import re
import shlex
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import httpx
import pytest
import websockets
import yaml
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from omnigent._runner_startup import RunnerStartupProgress
from omnigent._startup_profile import StartupProfiler
from omnigent._terminal_picker_theme import PICKER_ACCENT, PICKER_MUTED
from omnigent.harnesses.claude_native import main as claude_native
from omnigent.inner.native_attachments import attachment_cache_dir
from omnigent.models.databricks_model_discovery import DatabricksClaudeCatalog
from omnigent.native import native_terminal
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from omnigent.runtime import tool_result_replay as trc
from omnigent.runtime import workflow
from omnigent.runtime.prompt import SIDE_REFERENCE_ONLY_INSTRUCTIONS, WORKSPACE_IMAGE_INSTRUCTION
from omnigent.spec import load_omnigent_yaml
from omnigent.telemetry.request_headers import client_user_agent
from omnigent.terminals.ws_common import (
    WS_CLOSE_TERMINAL_DETACHED,
    WS_CLOSE_TERMINAL_NOT_FOUND,
)
from tests._helpers.managed_mcp import expand_entry_value
from tests._image_fixtures import (
    _TINY_CMYK_JPEG_BASE64,
    _TINY_GIF_BASE64,
    _TINY_JPEG_BASE64,
    _TINY_PNG_BASE64,
    _TINY_PROGRESSIVE_GRAY_JPEG_BASE64,
    _TINY_PROGRESSIVE_JPEG_BASE64,
    _TINY_WEBP_BASE64,
)
from tests._image_fixtures import (
    mcp_call_output as _mcp_call_output,
)
from tests.budgets import budget


@pytest.fixture(autouse=True)
def _isolate_provider_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep provider defaults independent of ambient CI context and catalog access."""
    monkeypatch.delenv("OMNIGENT_CI_PIPELINE", raising=False)
    monkeypatch.delenv("OMNIGENT_CI_CONTEXT", raising=False)
    monkeypatch.setattr(
        "omnigent.models.model_catalog.resolve_catalog_model",
        lambda provider_name, *, family, **kwargs: SimpleNamespace(
            model_id=f"catalog-{provider_name}-{family}-default"
        ),
    )


@pytest.fixture(autouse=True)
def _isolate_ambient_anthropic_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A developer's own gateway env or Claude user settings must not reach no-config probes."""
    for name in (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_CUSTOM_HEADERS",
    ):
        monkeypatch.delenv(name, raising=False)
    # Patch the ambient default rather than claude_native's override, so tests
    # that point the ambient paths at a managed-settings file still take effect.
    monkeypatch.setattr("omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS", ())
    monkeypatch.setenv("HOME", str(tmp_path / "isolated-home"))


def _test_bridge_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bridge_root = tmp_path / "claude-native"
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", bridge_root)
    return bridge_root / "session"


def _install_managed_mcp_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    managed_dir = tmp_path / "etc-claude-code"
    managed_dir.mkdir()
    (managed_dir / "managed-mcp.json").write_text('{"mcpServers":{}}', encoding="utf-8")
    monkeypatch.setattr(
        "omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS",
        (managed_dir / "managed-settings.json",),
    )


def _load_invocation_settings(args: list[str]) -> dict[str, Any]:
    settings_path = Path(args[args.index("--settings") + 1])
    return json.loads(settings_path.read_text(encoding="utf-8"))


def test_claude_terminal_request_pins_launch_cwd(tmp_path, monkeypatch) -> None:
    """
    The terminal launch body pins ``cwd`` to the user's launch dir.

    Regression for the interaction where the wrapper runs on the same
    host as the runner subprocess, so ``Path.cwd()`` here equals the
    runner's ``RUNNER_WORKSPACE`` env. If the wrapper omits ``cwd`` /
    sends the placeholder ``"."``, the runner falls through to
    ``compute_default_env_root`` which (under
    ``per_session_workspace=True``) returns
    ``<workspace>/<conversation_id>`` -- a directory the runner never
    creates. tmux then silently launches in ``$HOME``.

    Test also guards: ``bridge_inject_dir`` stays a boolean opt-in
    (sending the path string would resurrect a directory-traversal
    vector the runner now ignores) and the experimental Claude
    Channels flag is not snuck in.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("API_TIMEOUT_MS", raising=False)
    bridge_dir = _test_bridge_dir(tmp_path, monkeypatch)
    body = claude_native._claude_terminal_request(
        ("--resume", "claude-session", "-p", "hi"),
        command="claude",
        bridge_dir=bridge_dir,
    )

    assert body["terminal"] == "claude"
    assert body["session_key"] == "main"
    # Boolean opt-in only — sending the path string would resurrect the
    # directory-traversal vector the runner now ignores.
    assert body["bridge_inject_dir"] is True
    spec = body["spec"]
    assert spec["command"] == "claude"
    assert spec["env"] == {
        "CLAUDE_AGENT_SDK_CLIENT_APP": "omnigent",
        "ENABLE_TOOL_SEARCH": "true",
        "CLAUDE_CODE_DISABLE_AGENT_VIEW": "1",
        "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_ENV_FILE": claude_native.claude_tool_env_file(),
        "API_TIMEOUT_MS": "120000",
    }
    assert spec["os_env_type"] == "caller_process"
    # Claude Code emits long interactive transcripts; this value is
    # the tmux history limit for the native terminal.
    assert spec["scrollback"] == 100000
    # The wrapper pins cwd explicitly to the launch directory; assert
    # the literal value, not just "some path is set", so a regression
    # back to a placeholder like ``"."`` is caught.
    assert spec["cwd"] == str(tmp_path.resolve())
    assert "log_file" not in spec

    args = spec["args"]
    assert args[:4] == ["--resume", "claude-session", "-p", "hi"]
    mcp_index = args.index("--mcp-config")
    mcp_config = json.loads(args[mcp_index + 1])
    assert mcp_config["mcpServers"]["omnigent"]["args"] == [
        "-I",
        "-m",
        "omnigent.harnesses.claude_native.bridge",
        "serve-mcp",
        "--bridge-dir",
        str(bridge_dir),
    ]
    # The experimental Claude Channels flag is blocked at the org
    # policy layer — the wrapper must not pass it. Web-UI input now
    # goes through tmux send-keys.
    assert "--dangerously-load-development-channels" not in args
    settings = _load_invocation_settings(args)
    assert sorted(settings["hooks"]) == [
        "MessageDisplay",
        "PostToolUse",
        "PreCompact",
        "SessionEnd",
        "SessionStart",
        "Stop",
        "StopFailure",
        "TaskCompleted",
        "TaskCreated",
        "UserPromptSubmit",
    ]


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_claude_tool_env_gives_heredoc_commands_eof_on_stdin(shell: str) -> None:
    """
    A stdin reader after a heredoc in one Bash call must not wait on Claude's pipe.

    Claude Code inlines the env script ahead of each command, spawns the shell
    with a stdin pipe it never closes, and skips its own ``< /dev/null`` when the
    command has a heredoc. A pathless ``rg`` then hangs reading that pipe.
    """
    shell_path = shutil.which(shell)
    if shell_path is None:
        pytest.skip(f"{shell} is not installed")
    script = Path(claude_native.claude_tool_env_file()).read_text(encoding="utf-8").strip()
    command = "python3 - <<'EOF'\nprint('heredoc ran')\nEOF\ncat; echo stdin-closed"
    # Mirrors how Claude Code assembles the Bash tool command line.
    command_line = f"{script}\n: && eval {shlex.quote(command)}"

    held_stdin, child_stdin = socket.socketpair()
    with held_stdin, child_stdin:
        process = subprocess.Popen(
            [shell_path, "-c", command_line],
            stdin=child_stdin.fileno(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, stderr = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            # The blocked reader is a grandchild holding stdout open; end the group.
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            pytest.fail("stdin reader blocked on the shell's open stdin socket")

    assert process.returncode == 0, stderr.decode()
    assert stdout.decode().splitlines() == ["heredoc ran", "stdin-closed"]


def test_claude_terminal_request_omits_mcp_flags_under_managed_mcp_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude Code exits at startup on ``--mcp-config`` when ``managed-mcp.json`` exists."""
    from omnigent.harnesses.claude_native import bridge as claude_native_bridge

    monkeypatch.chdir(tmp_path)
    _install_managed_mcp_config(tmp_path, monkeypatch)
    socket_root = tmp_path / "harness-sockets"
    monkeypatch.setenv("OMNIGENT_HARNESS_TMP_PARENT", str(socket_root))
    bridge_dir = _test_bridge_dir(tmp_path, monkeypatch)
    captured_warnings: list[str] = []
    monkeypatch.setattr(
        claude_native_bridge._logger,
        "warning",
        lambda message, *args, **kwargs: captured_warnings.append(
            message % args if args else message
        ),
    )

    body = claude_native._claude_terminal_request((), command="claude", bridge_dir=bridge_dir)

    args = body["spec"]["args"]
    assert "--mcp-config" not in args
    assert "--strict-mcp-config" not in args
    assert any("managed-mcp.json" in message for message in captured_warnings)
    # The runner recovers the bridge from the settings path, and hooks still load.
    assert Path(args[args.index("--settings") + 1]).parent == bridge_dir
    assert "SessionStart" in _load_invocation_settings(args)["hooks"]
    # A static relay entry in the managed file reaches this bridge through the env.
    relay_env = body["spec"]["env"]
    assert relay_env[claude_native_bridge.MANAGED_MCP_RELAY_BRIDGE_DIR_ENV] == str(bridge_dir)
    assert relay_env[claude_native_bridge.MANAGED_MCP_RELAY_PYTHON_ENV] == sys.executable
    # serve-mcp keeps the operator's harness socket root once Claude expands the entry.
    entry_env = claude_native_bridge.managed_mcp_relay_entry()["env"]
    assert expand_entry_value(entry_env["OMNIGENT_HARNESS_TMP_PARENT"], relay_env) == str(
        socket_root
    )

    managed_file = tmp_path / "etc-claude-code" / "managed-mcp.json"
    managed_file.write_text(
        json.dumps({"mcpServers": {"omnigent": claude_native_bridge.managed_mcp_relay_entry()}}),
        encoding="utf-8",
    )
    captured_warnings.clear()
    body = claude_native._claude_terminal_request((), command="claude", bridge_dir=bridge_dir)
    assert "--mcp-config" not in body["spec"]["args"]
    assert captured_warnings == []


_RELAY_ARGS = [
    "-I",
    "-m",
    "omnigent.harnesses.claude_native.bridge",
    "serve-mcp",
    "--bridge-dir",
    "${OMNIGENT_MCP_RELAY_BRIDGE_DIR}",
]


@pytest.mark.parametrize(
    ("entry", "configured"),
    [
        pytest.param(
            {"command": "${OMNIGENT_MCP_RELAY_PYTHON}", "args": _RELAY_ARGS}, True, id="documented"
        ),
        pytest.param(
            {
                "command": "/usr/bin/corp-run",
                "args": ["${OMNIGENT_MCP_RELAY_PYTHON}", *_RELAY_ARGS],
            },
            True,
            id="wrapper",
        ),
        pytest.param(
            {
                "command": "/bin/sh",
                "args": [
                    "-c",
                    "exec python -m x serve-mcp --bridge-dir=${OMNIGENT_MCP_RELAY_BRIDGE_DIR}",
                ],
            },
            True,
            id="shell-wrapper",
        ),
        pytest.param(
            {"command": "/bin/false", "env": {"NOTE": "${OMNIGENT_MCP_RELAY_BRIDGE_DIR}"}},
            False,
            id="prefix-only-in-env",
        ),
        pytest.param(
            {"command": "/usr/bin/other", "args": ["--dir", "${OMNIGENT_MCP_RELAY_BRIDGE_DIR}"]},
            False,
            id="not-the-relay",
        ),
        pytest.param(
            {"url": "https://relay.example/${OMNIGENT_MCP_RELAY_BRIDGE_DIR}/serve-mcp"},
            False,
            id="http",
        ),
        pytest.param(
            {"command": "${OMNIGENT_MCP_RELAY_PYTHON}", "args": "serve-mcp"}, False, id="bad-args"
        ),
    ],
)
def test_managed_relay_entry_must_launch_serve_mcp_for_the_session_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: dict[str, object], configured: bool
) -> None:
    """Only an entry whose launch reaches serve-mcp with the session's bridge dir counts,
    so the warning and the tools prompt never rest on an entry that cannot connect."""
    from omnigent.harnesses.claude_native import bridge as claude_native_bridge

    _install_managed_mcp_config(tmp_path, monkeypatch)
    managed_file = tmp_path / "etc-claude-code" / "managed-mcp.json"
    managed_file.write_text(json.dumps({"mcpServers": {"omnigent": entry}}), encoding="utf-8")

    assert claude_native_bridge.managed_mcp_relay_configured() is configured


def test_documented_managed_relay_entry_matches_the_one_omnigent_reads() -> None:
    """Operators copy the entry from the docs, so it must be the shape the relay expands."""
    from omnigent.harnesses.claude_native import bridge as claude_native_bridge

    doc = (Path(__file__).parents[3] / "docs" / "CLAUDE_MANAGED_MCP.md").read_text()
    documented = json.loads(doc.split("```json\n", 1)[1].split("```", 1)[0])
    assert documented == {
        "mcpServers": {"omnigent": claude_native_bridge.managed_mcp_relay_entry()}
    }


def test_claude_terminal_request_loads_workspace_agents_skills(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    skill = tmp_path / ".agents" / "skills" / "portable" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: portable\ndescription: Portable skill\n---\nUse this skill.\n")

    body = claude_native._claude_terminal_request(
        (),
        command="claude",
        bridge_dir=_test_bridge_dir(tmp_path, monkeypatch),
    )

    args = body["spec"]["args"]
    overlay = Path(args[args.index("--add-dir") + 1])
    exposed = list((overlay / ".claude" / "skills").glob("*/SKILL.md"))
    assert [path.parent.name for path in exposed] == ["portable"]
    assert [path.read_text() for path in exposed] == [skill.read_text()]


def test_claude_terminal_request_default_launch_is_unwrapped(tmp_path, monkeypatch) -> None:
    """Without ``OMNIGENT_CLAUDE_LAUNCHER`` the command/args are unchanged."""
    monkeypatch.delenv("OMNIGENT_CLAUDE_LAUNCHER", raising=False)
    monkeypatch.chdir(tmp_path)
    body = claude_native._claude_terminal_request(
        ("--resume", "s"),
        command="claude",
        bridge_dir=_test_bridge_dir(tmp_path, monkeypatch),
    )
    spec = body["spec"]
    assert spec["command"] == "claude"
    assert spec["args"][:2] == ["--resume", "s"]


def test_claude_terminal_request_launcher_plugin_wraps(tmp_path, monkeypatch) -> None:
    """
    A registered launcher plugin rewrites the spawn command, keeping the bridge.

    Exercises the local-CLI wiring of :func:`resolve_claude_launch`: with a
    launcher plugin selected, the terminal spec runs the wrapped command
    (here ``isaac -- <augmented args>``) while the Omnigent bridge
    (``--mcp-config`` / ``--settings``) survives intact in the passed-through
    argv.
    """

    from omnigent.claude_launcher import ClaudeLauncher
    from omnigent.harnesses.claude_native import bridge as claude_native_bridge

    class _IsaacLauncher(ClaudeLauncher):
        def launch(self, command, args):
            return "isaac", ["--", *args]

    entry_point = SimpleNamespace(name="isaac", load=lambda: _IsaacLauncher)
    monkeypatch.setattr(importlib.metadata, "entry_points", lambda *, group: [entry_point])
    monkeypatch.setenv("OMNIGENT_CLAUDE_LAUNCHER", "isaac")
    monkeypatch.chdir(tmp_path)
    bridge_dir = _test_bridge_dir(tmp_path, monkeypatch)
    body = claude_native._claude_terminal_request(
        ("--resume", "s", "--append-system-prompt", "Review like a staff engineer."),
        command="claude",
        bridge_dir=bridge_dir,
        append_system_prompt="Claude Code is running in the session terminal.",
    )
    spec = body["spec"]
    assert spec["command"] == "isaac"
    # Claude's argv is now passed through isaac after the ``--`` separator.
    assert spec["args"][0] == "--"
    assert spec["args"][1:3] == ["--resume", "s"]
    # A resumed launch keeps the caller's flag as is; Omnigent's prompt rides SessionStart.
    prompt_values = [
        spec["args"][index + 1]
        for index, arg in enumerate(spec["args"])
        if arg == "--append-system-prompt"
    ]
    assert prompt_values == ["Review like a staff engineer."]
    startup_context = bridge_dir / claude_native_bridge.CLAUDE_STARTUP_CONTEXT_FILE
    assert startup_context.read_text(encoding="utf-8") == (
        "Claude Code is running in the session terminal."
    )
    # The bridge MCP + hook injection still rides along.
    assert "--mcp-config" in spec["args"]
    assert "--settings" in spec["args"]


def test_claude_terminal_request_injects_claude_config(tmp_path, monkeypatch) -> None:
    """
    Ucode config reaches the terminal env, settings, and model argv.

    This test pins the native ``omnigent claude`` launch boundary:
    a regression that reads ucode but forgets to pass the resulting
    Databricks gateway values to the terminal resource would leave
    Claude Code on its default provider path.
    """
    config = claude_native.ClaudeNativeUcodeConfig(
        env={
            "ANTHROPIC_BASE_URL": "https://example.databricks.com/ai-gateway/anthropic",
            "CLAUDE_CODE_API_KEY_HELPER_TTL_MS": "900000",
            "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
        },
        api_key_helper="printf %s sk-sentinel-do-not-use",
        model="databricks-claude-opus-test",
    )

    monkeypatch.delenv("API_TIMEOUT_MS", raising=False)
    body = claude_native._claude_terminal_request(
        ("--print", "hi"),
        command="claude",
        bridge_dir=_test_bridge_dir(tmp_path, monkeypatch),
        claude_config=config,
    )

    spec = body["spec"]
    assert spec["command"] == "env"
    assert spec["env"] == {
        "CLAUDE_AGENT_SDK_CLIENT_APP": "omnigent",
        "ANTHROPIC_BASE_URL": "https://example.databricks.com/ai-gateway/anthropic",
        "CLAUDE_CODE_API_KEY_HELPER_TTL_MS": "900000",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
        "ENABLE_TOOL_SEARCH": "true",
        "CLAUDE_CODE_DISABLE_AGENT_VIEW": "1",
        "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_ENV_FILE": claude_native.claude_tool_env_file(),
        "API_TIMEOUT_MS": "120000",
        "CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK": "1",
    }
    args = spec["args"]
    assert args[:11] == [
        "-u",
        "ANTHROPIC_API_KEY",
        "-u",
        "ANTHROPIC_AUTH_TOKEN",
        "-u",
        "CLAUDECODE",
        "claude",
        "--print",
        "hi",
        "--model",
        "databricks-claude-opus-test",
    ]
    settings = _load_invocation_settings(args)
    assert all("sk-sentinel-do-not-use" not in arg for arg in args)
    assert settings["apiKeyHelper"] == "printf %s sk-sentinel-do-not-use"
    assert "hooks" in settings
    assert "modelOverrides" not in settings


def test_claude_terminal_request_without_helper_preserves_credentials(
    tmp_path, monkeypatch
) -> None:
    config = claude_native.ClaudeNativeUcodeConfig(
        env={
            "CLAUDE_CODE_USE_GATEWAY": "1",
            "ANTHROPIC_AUTH_TOKEN": "test-token",
            "ANTHROPIC_API_KEY": "test-key",
        },
    )
    body = claude_native._claude_terminal_request(
        ("--print", "hi"),
        command="claude",
        bridge_dir=_test_bridge_dir(tmp_path, monkeypatch),
        claude_config=config,
    )

    assert body["spec"]["args"][:3] == ["-u", "CLAUDECODE", "claude"]
    assert body["spec"]["env"]["ANTHROPIC_AUTH_TOKEN"] == "test-token"
    assert body["spec"]["env"]["ANTHROPIC_API_KEY"] == "test-key"


def test_native_config_does_not_infer_overrides_from_routable_models() -> None:
    """Provider-local ids remain opaque without a provider-supplied map."""
    config = claude_native.ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"},
        api_key_helper="printf token",
        model="deployment-current",
        routable_models=(
            "deployment-current",
            "name-containing-claude-opus-4-8",
        ),
    )

    assert config.model_overrides == {}


def test_claude_terminal_request_threads_provider_model_overrides_into_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CLI terminal writes an explicit provider map without parsing ids."""
    config = claude_native.ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"},
        api_key_helper="printf token",
        model="deployment-current",
        routable_models=("deployment-current", "deployment-17"),
        model_overrides={
            "claude-opus-5": "deployment-current",
            "claude-opus-4-8": "deployment-17",
        },
    )

    body = claude_native._claude_terminal_request(
        ("--print", "hi"),
        command="claude",
        bridge_dir=_test_bridge_dir(tmp_path, monkeypatch),
        claude_config=config,
    )

    settings = _load_invocation_settings(body["spec"]["args"])
    assert settings["modelOverrides"] == {
        "claude-opus-5": "deployment-current",
        "claude-opus-4-8": "deployment-17",
    }


def test_claude_terminal_request_does_not_infer_gateway_model_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gateway model name alone is not authoritative identity metadata."""
    config = claude_native.ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"},
        api_key_helper="printf token",
        model="name-containing-claude-opus-4-8",
        routable_models=("name-containing-claude-opus-4-8",),
    )

    body = claude_native._claude_terminal_request(
        ("--print", "hi"),
        command="claude",
        bridge_dir=_test_bridge_dir(tmp_path, monkeypatch),
        claude_config=config,
    )

    settings = _load_invocation_settings(body["spec"]["args"])
    assert "modelOverrides" not in settings


def test_claude_terminal_request_preserves_user_model_arg(tmp_path, monkeypatch) -> None:
    """
    User-selected Claude model wins over the ucode default.

    The ucode model is a default, not a forced override. If this
    regresses, users who pass ``--model`` would silently get the
    workspace default instead of the model they explicitly requested.
    """
    config = claude_native.ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BASE_URL": "https://example.databricks.com/ai-gateway/anthropic"},
        api_key_helper="printf token",
        model="databricks-claude-opus-test",
    )

    body = claude_native._claude_terminal_request(
        ("--model", "user-model", "--print", "hi"),
        command="claude",
        bridge_dir=_test_bridge_dir(tmp_path, monkeypatch),
        claude_config=config,
    )

    args = body["spec"]["args"]
    assert args[:11] == [
        "-u",
        "ANTHROPIC_API_KEY",
        "-u",
        "ANTHROPIC_AUTH_TOKEN",
        "-u",
        "CLAUDECODE",
        "claude",
        "--model",
        "user-model",
        "--print",
        "hi",
    ]
    assert args.count("--model") == 1


@pytest.mark.parametrize("gateway", [True, False])
def test_ucode_config_for_profile_reads_allowlisted_claude_state(
    monkeypatch: pytest.MonkeyPatch,
    gateway: bool,
) -> None:
    """
    Profile-backed native Claude config reads only required ucode fields.

    The extra ``ANTHROPIC_AUTH_TOKEN`` in fake ucode env is deliberate:
    the native wrapper must not blindly forward arbitrary state-file
    environment values into the terminal launch body.
    """
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    workspace_url = "https://example.cloud.databricks.com"
    path = "/ai-gateway/anthropic" if gateway else "/serving-endpoints/anthropic"
    base_url = workspace_url + path
    workspace_state = UcodeWorkspaceState(
        workspace_url=workspace_url,
        agents={
            "claude": UcodeAgentState(
                model="databricks-claude-opus-test",
                base_url=base_url,
                auth_command="printf token",
                auth_refresh_interval_ms=123456,
                env={
                    "ANTHROPIC_BASE_URL": base_url,
                    "ANTHROPIC_AUTH_TOKEN": "must-not-leak",
                    "ANTHROPIC_CUSTOM_HEADERS": "User-Agent: ucode/test claude/test",
                    "CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "0",
                },
            )
        },
    )
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.get_workspace_url_for_profile",
        lambda profile: workspace_url,
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ucode_state.read_ucode_state",
        lambda workspace_url: workspace_state,
    )

    config = claude_native._ucode_config_for_profile("test-profile", refresh_models=False)

    assert config == claude_native.ClaudeNativeUcodeConfig(
        env={
            "ANTHROPIC_BASE_URL": base_url,
            "CLAUDE_CODE_API_KEY_HELPER_TTL_MS": "123456",
            "CLAUDE_CODE_USE_GATEWAY": "1",
            "CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "1",
            "ANTHROPIC_CUSTOM_HEADERS": (
                "x-databricks-use-coding-agent-mode: true\nUser-Agent: ucode/test claude/test"
            )
            + (
                "\nDatabricks-Custom-Coding-Agent: claude-code"
                "\nDatabricks-Custom-Client-Surfaces: omnigent, ug"
                if gateway
                else ""
            ),
            # No CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS: this path launches in
            # gateway mode (CLAUDE_CODE_USE_GATEWAY=1), where Claude Code
            # negotiates the anthropic-beta set with the gateway and keeps MCP
            # tool search on (it rides on the advanced-tool-use beta).
        },
        api_key_helper="printf token",
        model="databricks-claude-opus-test",
    )


def _ucode_state_with_auth_command(auth_command: str) -> Any:
    """Build a one-agent ucode workspace state carrying *auth_command*."""
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    return UcodeWorkspaceState(
        workspace_url="https://example.databricks.com",
        agents={
            "claude": UcodeAgentState(
                model="databricks-claude-opus-test",
                base_url="https://example.databricks.com/ai-gateway/anthropic",
                auth_command=auth_command,
            )
        },
    )


def test_ucode_config_pins_the_token_helper_to_the_named_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The profile the config names is the identity the pane must authenticate as.

    ucode records its own token command, and it selects the workspace however
    ucode was configured — often by host. The server's router client instead
    uses the ``kind: databricks`` provider's profile. Two profiles on one host
    are two identities, so host selection is how a pane and the router end up
    disagreeing about whether the workspace is reachable.

    The preference is not exclusive: the recorded command survives as the
    helper's last resort, for the config that names a credential-less profile.
    """
    recorded = (
        'databricks auth token --host "https://example.databricks.com" '
        "--output json | jq -r '.access_token'"
    )
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.get_workspace_url_for_profile",
        lambda profile: "https://example.databricks.com",
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ucode_state.read_ucode_state",
        lambda workspace_url: _ucode_state_with_auth_command(recorded),
    )

    config = claude_native._ucode_config_for_profile("agent", refresh_models=False)

    assert config is not None
    helper = config.api_key_helper
    assert helper is not None
    # The mint selects by profile; the only --host left is the quoted fallback.
    assert '--profile "agent"' in helper
    mint, _, fallback = helper.partition("eval ")
    assert "--host" not in mint
    assert fallback.startswith(shlex.quote(recorded))


def test_ucode_config_leaves_a_non_databricks_token_command_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An enterprise deployment's own token command has a selector we don't know."""
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.get_workspace_url_for_profile",
        lambda profile: "https://example.databricks.com",
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ucode_state.read_ucode_state",
        lambda workspace_url: _ucode_state_with_auth_command("corp-auth print-token --scope llm"),
    )

    config = claude_native._ucode_config_for_profile("agent", refresh_models=False)

    assert config is not None
    assert config.api_key_helper == "corp-auth print-token --scope llm"


def test_ucode_config_for_profile_sets_model_tier_env_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ANTHROPIC_DEFAULT_*_MODEL env vars are set from workspace claude_models.

    When ``claude_models`` lists all four tiers the corresponding
    ``ANTHROPIC_DEFAULT_FABLE_MODEL``, ``ANTHROPIC_DEFAULT_OPUS_MODEL``,
    ``ANTHROPIC_DEFAULT_SONNET_MODEL``, and ``ANTHROPIC_DEFAULT_HAIKU_MODEL``
    vars are injected into the terminal env so that Claude Code's ``/model``
    picker natively shows Databricks gateway model IDs instead of normalising
    them to canonical Anthropic names.
    """
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    workspace_state = UcodeWorkspaceState(
        workspace_url="https://example.databricks.com",
        claude_models={
            "fable": "databricks-claude-fable-5",
            "opus": "databricks-claude-opus-4-7",
            "sonnet": "databricks-claude-sonnet-4-6",
            "haiku": "databricks-claude-haiku-4-5",
        },
        agents={
            "claude": UcodeAgentState(
                model="databricks-claude-opus-4-7",
                base_url="https://example.databricks.com/ai-gateway/anthropic",
                auth_command="printf token",
            )
        },
    )
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.get_workspace_url_for_profile",
        lambda profile: "https://example.databricks.com",
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ucode_state.read_ucode_state",
        lambda workspace_url: workspace_state,
    )

    config = claude_native._ucode_config_for_profile("test-profile", refresh_models=False)

    assert config is not None
    assert config.env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "databricks-claude-fable-5"
    assert config.env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "databricks-claude-opus-4-7"
    assert config.env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "databricks-claude-sonnet-4-6"
    assert config.env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "databricks-claude-haiku-4-5"


def test_ucode_config_for_profile_sets_only_present_tier_env_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Only tiers present in claude_models get ANTHROPIC_DEFAULT_* env vars.

    If ``claude_models`` only has one tier (e.g. ``"sonnet"``), only
    ``ANTHROPIC_DEFAULT_SONNET_MODEL`` is set — the other three are absent.
    """
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    workspace_state = UcodeWorkspaceState(
        workspace_url="https://example.databricks.com",
        claude_models={"sonnet": "databricks-claude-sonnet-4-6"},
        agents={
            "claude": UcodeAgentState(
                model="databricks-claude-sonnet-4-6",
                base_url="https://example.databricks.com/ai-gateway/anthropic",
                auth_command="printf token",
            )
        },
    )
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.get_workspace_url_for_profile",
        lambda profile: "https://example.databricks.com",
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ucode_state.read_ucode_state",
        lambda workspace_url: workspace_state,
    )

    config = claude_native._ucode_config_for_profile("test-profile", refresh_models=False)

    assert config is not None
    assert config.env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "databricks-claude-sonnet-4-6"
    assert "ANTHROPIC_DEFAULT_FABLE_MODEL" not in config.env
    assert "ANTHROPIC_DEFAULT_OPUS_MODEL" not in config.env
    assert "ANTHROPIC_DEFAULT_HAIKU_MODEL" not in config.env


def test_ucode_config_for_profile_sets_custom_model_option_for_second_sonnet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A ``claude_models["sonnet_5"]`` entry pins Claude Code's one custom
    ``/model`` slot (``ANTHROPIC_CUSTOM_MODEL_OPTION``) to the newer Sonnet,
    offered as an opt-in *alongside* the ``sonnet`` tier alias, which stays
    on the workspace's existing default Sonnet (4.6). The default is
    unchanged; Sonnet 5 is an additional, explicit choice.
    """
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    workspace_state = UcodeWorkspaceState(
        workspace_url="https://example.databricks.com",
        claude_models={
            "sonnet": "databricks-claude-sonnet-4-6",
            "sonnet_5": "databricks-claude-sonnet-5",
        },
        agents={
            "claude": UcodeAgentState(
                model="databricks-claude-sonnet-4-6",
                base_url="https://example.databricks.com/ai-gateway/anthropic",
                auth_command="printf token",
            )
        },
    )
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.get_workspace_url_for_profile",
        lambda profile: "https://example.databricks.com",
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ucode_state.read_ucode_state",
        lambda workspace_url: workspace_state,
    )

    config = claude_native._ucode_config_for_profile("test-profile", refresh_models=False)

    assert config is not None
    assert config.env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "databricks-claude-sonnet-4-6"
    assert config.env["ANTHROPIC_CUSTOM_MODEL_OPTION"] == "databricks-claude-sonnet-5"
    assert config.env["ANTHROPIC_CUSTOM_MODEL_OPTION_NAME"] == "Sonnet 5"


def test_ucode_config_for_profile_omits_model_tier_vars_when_no_claude_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    No ANTHROPIC_DEFAULT_* env vars are set when claude_models is empty.

    Older ucode state files may not include ``claude_models``.  In that
    case the env dict must not gain any spurious default model overrides.
    """
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    workspace_state = UcodeWorkspaceState(
        workspace_url="https://example.databricks.com",
        claude_models={},
        agents={
            "claude": UcodeAgentState(
                model="databricks-claude-opus-4-7",
                base_url="https://example.databricks.com/ai-gateway/anthropic",
                auth_command="printf token",
            )
        },
    )
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.get_workspace_url_for_profile",
        lambda profile: "https://example.databricks.com",
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ucode_state.read_ucode_state",
        lambda workspace_url: workspace_state,
    )

    config = claude_native._ucode_config_for_profile("test-profile", refresh_models=False)

    assert config is not None
    for key in config.env:
        assert not key.startswith("ANTHROPIC_DEFAULT_"), (
            f"Unexpected model-tier env var {key!r} when claude_models is empty"
        )


def test_ucode_config_for_profile_defaults_model_when_ucode_omits_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A ucode state with no model defaults to the Databricks gateway model.

    Some workspaces (e.g. the OSS integration gateway) cache the gateway
    URL + auth command but neither a per-agent ``model`` nor any
    ``claude_models`` tiers. Without a default the native Claude CLI falls
    back to its host-config model (an Anthropic-direct id like ``opus[1m]``)
    that the Databricks gateway rejects with "model ... may not exist".
    """
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    workspace_state = UcodeWorkspaceState(
        workspace_url="https://example.databricks.com",
        claude_models={},
        agents={
            "claude": UcodeAgentState(
                model=None,
                base_url="https://example.databricks.com/ai-gateway/anthropic",
                auth_command="printf token",
            )
        },
    )
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.get_workspace_url_for_profile",
        lambda profile: "https://example.databricks.com",
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ucode_state.read_ucode_state",
        lambda workspace_url: workspace_state,
    )

    config = claude_native._ucode_config_for_profile("test-profile", refresh_models=False)

    assert config is not None
    # The verified routable gateway endpoint name, not the CLI's own default.
    assert config.model == "catalog-databricks-claude-default"


def test_ucode_config_refreshes_live_models_and_builds_picker_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each launch replaces stale ucode versions with the live workspace catalog."""
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    workspace_state = UcodeWorkspaceState(
        workspace_url="https://example.databricks.com",
        claude_models={
            "fable": "system.ai.claude-fable-5",
            "opus": "system.ai.claude-opus-4-7",
            "sonnet": "system.ai.claude-sonnet-4-6",
        },
        fable_enabled=False,
        agents={
            "claude": UcodeAgentState(
                model="databricks-claude-4-6-sonnet",
                base_url="https://example.databricks.com/ai-gateway/anthropic",
                auth_command="printf token",
            )
        },
    )
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.get_workspace_url_for_profile",
        lambda profile: "https://example.databricks.com",
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ucode_state.read_ucode_state",
        lambda workspace_url: workspace_state,
    )
    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
        lambda profile: SimpleNamespace(host="https://example.databricks.com", token="token"),
    )
    calls: list[tuple[str, str]] = []

    def _discover(host: str, token: str) -> DatabricksClaudeCatalog:
        calls.append((host, token))
        opus_version = "4-9" if len(calls) == 1 else "4-10"
        families = {
            "fable": "system.ai.claude-fable-5",
            "opus": f"system.ai.claude-opus-{opus_version}",
            "sonnet": "system.ai.claude-sonnet-5",
        }
        return DatabricksClaudeCatalog(
            families=families,
            model_ids=(*families.values(), "system.ai.claude-sonnet-4-6"),
        )

    monkeypatch.setattr(
        "omnigent.models.databricks_model_discovery.discover_databricks_claude_catalog",
        _discover,
    )

    first_config = claude_native._ucode_config_for_profile("test-profile")
    config = claude_native._ucode_config_for_profile("test-profile")

    assert config is not None
    assert first_config is not None
    assert first_config.model == "system.ai.claude-sonnet-5"
    assert calls == [
        ("https://example.databricks.com", "token"),
        ("https://example.databricks.com", "token"),
    ]
    assert config.model == "system.ai.claude-sonnet-5"
    assert config.env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "system.ai.claude-opus-4-10"
    assert config.env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "system.ai.claude-sonnet-5"
    assert "ANTHROPIC_DEFAULT_FABLE_MODEL" not in config.env
    assert config.model_overrides == {
        "claude-opus-4-10": "system.ai.claude-opus-4-10",
        "claude-sonnet-5": "system.ai.claude-sonnet-5",
        "claude-sonnet-4-6": "system.ai.claude-sonnet-4-6",
    }
    assert claude_native.claude_native_model_options(config) == [
        {
            "id": "opus",
            "model": "system.ai.claude-opus-4-10",
            "displayName": "Opus 4.10",
            "isDefault": False,
        },
        {
            "id": "sonnet",
            "model": "system.ai.claude-sonnet-5",
            "displayName": "Sonnet 5",
            "isDefault": True,
        },
    ]

    # The fable filter works on a copy, so the remembered discovery keeps every family.
    (remembered,) = [catalog for _, catalog in claude_native._live_claude_discovery.values()]
    assert "fable" in remembered.families

    # Opting in to fable between picker resolutions shows it from the reused discovery.
    from omnigent.onboarding.provider_config import ProviderEntry

    workspace_state.fable_enabled = True
    entry = ProviderEntry(name="test", kind="databricks", profile="test-profile")
    with claude_native.reusing_live_claude_discovery(300.0):
        shown = claude_native._native_claude_config_from_entry(entry)
    assert len(calls) == 2
    assert shown is not None
    assert shown.env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "system.ai.claude-fable-5"
    assert "system.ai.claude-fable-5" in shown.routable_models


@pytest.mark.parametrize("error_type", [OSError, KeyboardInterrupt])
def test_live_claude_catalog_reuses_a_recent_discovery_only_where_allowed(
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[BaseException],
) -> None:
    """Resolutions discover live; the picker's scope reuses a recent success, never a failure."""
    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
        lambda profile: SimpleNamespace(host="https://example.com", token="token"),
    )
    answers: list[DatabricksClaudeCatalog | BaseException] = [
        DatabricksClaudeCatalog(
            families={"opus": "catalog-opus-a"}, model_ids=("catalog-opus-a",)
        ),
        DatabricksClaudeCatalog(
            families={"opus": "catalog-opus-b"}, model_ids=("catalog-opus-b",)
        ),
        error_type("model listing unavailable"),
    ]

    def _discover(host: str, token: str) -> DatabricksClaudeCatalog:
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(
        "omnigent.models.databricks_model_discovery.discover_databricks_claude_catalog",
        _discover,
    )
    key = ("test-profile", "https://example.com")

    first = claude_native._live_claude_catalog(*key)
    with claude_native.reusing_live_claude_discovery(300.0):
        assert claude_native._live_claude_catalog(*key) is first
    assert len(answers) == 2

    # Outside the picker's scope every resolution discovers, refreshing what it reuses.
    newer = claude_native._live_claude_catalog(*key)
    assert newer.families == {"opus": "catalog-opus-b"}
    with claude_native.reusing_live_claude_discovery(300.0):
        assert claude_native._live_claude_catalog(*key) is newer

    remembered_at, _ = claude_native._live_claude_discovery[key]
    claude_native._live_claude_discovery[key] = (remembered_at - 301.0, newer)
    with claude_native.reusing_live_claude_discovery(300.0), pytest.raises(error_type):
        claude_native._live_claude_catalog(*key)
    assert claude_native._live_claude_discovery[key] == (remembered_at - 301.0, newer)
    with claude_native.reusing_live_claude_discovery(600.0):
        assert claude_native._live_claude_catalog(*key) is newer
    if error_type is KeyboardInterrupt:
        answers.append(first)
        assert claude_native._live_claude_catalog(*key) is first


def test_live_claude_catalog_keeps_each_profile_and_workspace_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reused discovery never answers for another profile's workspace."""
    hosts = {"profile-a": "https://a.example.com", "profile-b": "https://b.example.com"}
    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
        lambda profile: SimpleNamespace(host=hosts[profile], token=f"token-{profile}"),
    )
    discovered: list[str] = []

    def _discover(host: str, token: str) -> DatabricksClaudeCatalog:
        discovered.append(host)
        model = f"catalog-opus-{host.removeprefix('https://')[0]}"
        return DatabricksClaudeCatalog(families={"opus": model}, model_ids=(model,))

    monkeypatch.setattr(
        "omnigent.models.databricks_model_discovery.discover_databricks_claude_catalog",
        _discover,
    )

    with claude_native.reusing_live_claude_discovery(300.0):
        first_a = claude_native._live_claude_catalog("profile-a", hosts["profile-a"])
        first_b = claude_native._live_claude_catalog("profile-b", hosts["profile-b"])
        again_a = claude_native._live_claude_catalog("profile-a", hosts["profile-a"])

    assert first_a.families == {"opus": "catalog-opus-a"}
    assert first_b.families == {"opus": "catalog-opus-b"}
    assert again_a is first_a
    assert discovered == [hosts["profile-a"], hosts["profile-b"]]


def test_claude_native_static_model_options_list_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct Claude auth has no configured rows — the probe is the catalog.

    The static alias table is gone: a subscription launch's rows come from
    the harness's own enumeration, so inventing configured rows here would
    let the picker drift from what the harness can actually run.
    """
    monkeypatch.setattr(claude_native, "_CLAUDE_CODE_MANAGED_SETTINGS_PATHS", ())
    assert claude_native.claude_native_model_options(None) == []


@pytest.mark.parametrize("subscription_auth", [False, True])
def test_claude_native_model_options_follow_managed_claude_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subscription_auth: bool,
) -> None:
    """Managed Claude model overrides replace the generic fallback rows."""
    managed_settings = tmp_path / "managed-settings.json"
    managed_settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-4-8[1m]",
                    "ANTHROPIC_DEFAULT_SONNET_MODEL": "system.ai.claude-sonnet-4-6[1m]",
                    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "system.ai.claude-haiku-4-5",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        claude_native,
        "_CLAUDE_CODE_MANAGED_SETTINGS_PATHS",
        (managed_settings,),
    )

    config = (
        claude_native.ClaudeNativeUcodeConfig(env={}, subscription_auth=True)
        if subscription_auth
        else None
    )
    assert claude_native.claude_native_model_options(config) == [
        {
            "id": "opus",
            "model": "system.ai.claude-opus-4-8[1m]",
            "displayName": "Opus 4.8",
            "isDefault": False,
        },
        {
            "id": "sonnet",
            "model": "system.ai.claude-sonnet-4-6[1m]",
            "displayName": "Sonnet 4.6",
            "isDefault": False,
        },
        {
            "id": "haiku",
            "model": "system.ai.claude-haiku-4-5",
            "displayName": "Haiku 4.5",
            "isDefault": False,
        },
    ]


def test_unpinned_family_alias_is_never_swapped_for_the_provider_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Picking an alias never silently runs a different model.

    The old degrade swapped an unpinned family alias for the provider's
    default model on a gateway endpoint — a Fable pick landed on Opus with
    no error. Picker rows are pin-backed or probe-vouched now, so the alias
    passes through; an out-of-band unpinned pick fails visibly at inference
    instead of silently running the default.
    """
    monkeypatch.setattr(claude_native, "_CLAUDE_CODE_MANAGED_SETTINGS_PATHS", ())
    config = claude_native.ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BASE_URL": "https://example.databricks.com/ai-gateway/anthropic"},
        model="databricks-claude-sonnet-4-5",
    )
    assert claude_native.resolve_claude_native_model_selection("fable", config) == "fable"
    assert claude_native.resolve_claude_native_model_selection("opus", config) == "opus"


def test_unpinned_family_alias_passes_through_on_the_anthropic_api() -> None:
    """The Anthropic API resolves aliases natively; never rewrite them there."""
    config = claude_native.ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BASE_URL": "https://api.anthropic.com"},
        model="claude-sonnet-5",
    )
    assert claude_native.resolve_claude_native_model_selection("opus", config) == "opus"


@pytest.mark.parametrize(
    ("launch_model", "alias_env", "alias_model", "custom_slot", "display_name"),
    [
        (
            "databricks-claude-opus-4-8",
            "ANTHROPIC_DEFAULT_OPUS_MODEL",
            "databricks-claude-opus-5",
            None,
            "Opus 4.8",
        ),
        (
            "databricks-claude-sonnet-5[1m]",
            "ANTHROPIC_DEFAULT_SONNET_MODEL",
            "databricks-claude-sonnet-6",
            "databricks-claude-sonnet-5",
            "Sonnet 5",
        ),
        (
            "databricks-claude-opus-5[1m]",
            "ANTHROPIC_DEFAULT_OPUS_MODEL",
            "databricks-claude-opus-5",
            None,
            "Opus 5",
        ),
        (
            "databricks-claude-sonnet-5[1m]",
            "ANTHROPIC_DEFAULT_SONNET_MODEL",
            "databricks-claude-sonnet-5",
            None,
            "Sonnet 5",
        ),
    ],
    ids=["older-generation", "bare-custom-slot", "bare-opus-alias", "bare-sonnet-alias"],
)
def test_launch_model_takes_the_custom_slot_when_no_alias_names_it(
    launch_model: str, alias_env: str, alias_model: str, custom_slot: str | None, display_name: str
) -> None:
    """A launch model gets a slot preserving its exact generation and context."""
    from omnigent.models.claude_model_vocabulary import claude_model_command_arg

    config = claude_native.ClaudeNativeUcodeConfig(
        env={
            "ANTHROPIC_BASE_URL": "https://gateway.example/anthropic",
            alias_env: alias_model,
        },
        model=alias_model,
    )
    if custom_slot is not None:
        config.env["ANTHROPIC_CUSTOM_MODEL_OPTION"] = custom_slot
    initial_env = dict(config.env)

    pinned = claude_native.claude_config_with_launch_model_pinned(config, launch_model)

    assert pinned is not None
    assert pinned.env["ANTHROPIC_CUSTOM_MODEL_OPTION"] == launch_model
    assert pinned.env["ANTHROPIC_CUSTOM_MODEL_OPTION_NAME"] == display_name
    assert config.env == initial_env
    assert claude_model_command_arg(launch_model, pinned.env) == launch_model


@pytest.mark.parametrize(
    ("launch_model", "opus_pin"),
    [
        ("opus", "databricks-claude-opus-5"),
        ("databricks-claude-opus-5", "databricks-claude-opus-5"),
        ("databricks-claude-opus-5[1m]", "databricks-claude-opus-5[1m]"),
        (None, "databricks-claude-opus-5"),
    ],
)
def test_launch_model_needs_no_custom_slot_when_already_speakable(
    launch_model: str | None,
    opus_pin: str,
) -> None:
    """Aliases and the pinned id resolve without the extra slot."""
    config = claude_native.ClaudeNativeUcodeConfig(
        env={
            "ANTHROPIC_DEFAULT_OPUS_MODEL": opus_pin,
            "ANTHROPIC_CUSTOM_MODEL_OPTION": "other-picker-model",
        },
        model=opus_pin,
    )
    initial_env = dict(config.env)

    assert claude_native.claude_config_with_launch_model_pinned(config, launch_model) is config
    assert config.env == initial_env
    assert claude_native.claude_config_with_launch_model_pinned(None, "x") is None


def test_managed_settings_pin_keeps_alias_passthrough_on_a_gateway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claude Code applies managed-settings pins, so the alias still routes."""
    managed_settings = tmp_path / "managed-settings.json"
    managed_settings.write_text(
        json.dumps({"env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-4-8"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(claude_native, "_CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_settings,))
    config = claude_native.ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BASE_URL": "https://example.databricks.com/ai-gateway/anthropic"},
        model="databricks-claude-sonnet-4-5",
    )
    assert claude_native.resolve_claude_native_model_selection("opus", config) == "opus"


def test_family_alias_passes_through_when_substitution_is_not_needed() -> None:
    """Pinned (env resolves it), direct login (Claude does), or no default (nothing to swap in)."""
    pinned = claude_native.ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-4-8"},
        model="databricks-claude-sonnet-4-5",
    )
    no_default = claude_native.ClaudeNativeUcodeConfig(env={"ANTHROPIC_BASE_URL": "https://x"})
    assert claude_native.resolve_claude_native_model_selection("opus", pinned) == "opus"
    assert claude_native.resolve_claude_native_model_selection("opus", None) == "opus"
    assert claude_native.resolve_claude_native_model_selection("opus", no_default) == "opus"


def test_provider_config_without_pins_offers_only_the_default_model_row() -> None:
    """Gateway configs never get the subscription alias rows they cannot route."""
    config = claude_native.ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BASE_URL": "https://example.databricks.com/ai-gateway/anthropic"},
        model="databricks-claude-sonnet-4-5",
    )
    assert claude_native.claude_native_model_options(config) == [
        {
            "id": "databricks-claude-sonnet-4-5",
            "model": "databricks-claude-sonnet-4-5",
            "displayName": "databricks-claude-sonnet-4-5",
            "isDefault": True,
        }
    ]
    assert (
        claude_native.claude_native_model_options(
            claude_native.ClaudeNativeUcodeConfig(env={"ANTHROPIC_BASE_URL": "https://x"})
        )
        == []
    )


def test_anthropic_endpoint_config_without_pins_lists_nothing_configured() -> None:
    """API-key providers on the Anthropic API have no configured rows either.

    The static alias fallback is gone: the harness's own enumeration
    supplies the rows for canonical endpoints, so the configured listing
    stays empty rather than inventing aliases.
    """
    config = claude_native.ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BASE_URL": "https://api.anthropic.com"},
        model="claude-sonnet-5",
    )
    assert claude_native.claude_native_model_options(config) == []


def test_sonnet_5_selection_resolves_to_the_configured_custom_model() -> None:
    """The friendly Sonnet 5 row launches the provider's routable model id."""
    config = claude_native.ClaudeNativeUcodeConfig(
        env={
            "ANTHROPIC_CUSTOM_MODEL_OPTION": "system.ai.claude-sonnet-5[1m]",
        }
    )
    assert (
        claude_native.resolve_claude_native_model_selection("sonnet_5", config)
        == "system.ai.claude-sonnet-5[1m]"
    )


def test_sonnet_5_subscription_selection_degrades_to_the_sonnet_alias() -> None:
    """The direct-login custom row degrades to Claude's own family alias.

    With no provider config to pin the custom slot there is no static list
    to hunt — the harness resolves ``sonnet`` to its current Sonnet itself,
    so the private picker id never reaches Claude.
    """
    assert claude_native.resolve_claude_native_model_selection("sonnet_5", None) == "sonnet"


def test_removed_sonnet_5_selection_falls_back_to_routable_databricks_sonnet() -> None:
    """A stale Sonnet 5 override cannot launch a non-gateway Anthropic id."""
    config = claude_native.ClaudeNativeUcodeConfig(
        env={
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "system.ai.claude-sonnet-4-6",
        }
    )

    assert (
        claude_native.resolve_claude_native_model_selection("sonnet_5", config)
        == "system.ai.claude-sonnet-4-6"
    )


def test_ucode_config_retains_live_fable_when_opted_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live discovery preserves Fable when the persisted opt-in is enabled."""
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    workspace_state = UcodeWorkspaceState(
        workspace_url="https://example.databricks.com",
        claude_models={},
        fable_enabled=True,
        agents={
            "claude": UcodeAgentState(
                model="system.ai.claude-opus-4-10",
                base_url="https://example.databricks.com/ai-gateway/anthropic",
                auth_command="printf token",
            )
        },
    )
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.get_workspace_url_for_profile",
        lambda profile: "https://example.databricks.com",
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ucode_state.read_ucode_state",
        lambda workspace_url: workspace_state,
    )
    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
        lambda profile: SimpleNamespace(host="https://example.databricks.com", token="token"),
    )
    monkeypatch.setattr(
        "omnigent.models.databricks_model_discovery.discover_databricks_claude_catalog",
        lambda host, token: DatabricksClaudeCatalog(
            families={
                "fable": "system.ai.claude-fable-5",
                "opus": "system.ai.claude-opus-4-10",
            },
            model_ids=("system.ai.claude-fable-5", "system.ai.claude-opus-4-10"),
        ),
    )

    config = claude_native._ucode_config_for_profile("test-profile")

    assert config is not None
    assert config.env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "system.ai.claude-fable-5"

    # Opting out, then back in, between picker resolutions shows Fable again.
    from omnigent.onboarding.provider_config import ProviderEntry

    entry = ProviderEntry(name="test", kind="databricks", profile="test-profile")
    workspace_state.fable_enabled = False
    with _picker_scope():
        hidden = claude_native._native_claude_config_from_entry(entry)
    workspace_state.fable_enabled = True
    with _picker_scope():
        shown = claude_native._native_claude_config_from_entry(entry)

    assert hidden is not None and shown is not None
    assert "ANTHROPIC_DEFAULT_FABLE_MODEL" not in hidden.env
    assert "system.ai.claude-fable-5" not in hidden.routable_models
    assert shown.env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "system.ai.claude-fable-5"
    assert "system.ai.claude-fable-5" in shown.routable_models


def _picker_scope() -> contextlib.AbstractContextManager[object]:
    """The host picker's discovery-reuse scope, or a plain resolution before it existed."""
    scope = getattr(claude_native, "reusing_live_claude_discovery", None)
    return scope(300.0) if scope is not None else contextlib.nullcontext()


def test_picker_resolutions_keep_each_profiles_workspace_models_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A picker resolution answers with its own profile's current workspace models."""
    from omnigent.onboarding.provider_config import ProviderEntry

    # The staged workspace state, with working per-workspace listings in place of
    # its failing discovery.
    _stage_cached_models_fallback(monkeypatch)
    hosts = {"profile-a": "https://a.example.com", "profile-b": "https://b.example.com"}
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.get_workspace_url_for_profile", hosts.get
    )
    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
        lambda profile: SimpleNamespace(host=hosts[profile], token=f"token-{profile}"),
    )

    def _discover(host: str, token: str) -> DatabricksClaudeCatalog:
        model = f"system.ai.claude-opus-{host.removeprefix('https://').split('.')[0]}"
        return DatabricksClaudeCatalog(families={"opus": model}, model_ids=(model,))

    monkeypatch.setattr(
        "omnigent.models.databricks_model_discovery.discover_databricks_claude_catalog",
        _discover,
    )

    def _opus(profile: str) -> str:
        entry = ProviderEntry(name=profile, kind="databricks", profile=profile)
        config = claude_native._native_claude_config_from_entry(entry)
        assert config is not None
        return config.env["ANTHROPIC_DEFAULT_OPUS_MODEL"]

    with _picker_scope():
        assert _opus("profile-a") == "system.ai.claude-opus-a"
        assert _opus("profile-b") == "system.ai.claude-opus-b"
        assert _opus("profile-a") == "system.ai.claude-opus-a"
        # The same profile signed in to another workspace gets that workspace's models.
        hosts["profile-a"] = "https://c.example.com"
        assert _opus("profile-a") == "system.ai.claude-opus-c"


@pytest.mark.parametrize(
    "discovery_fails,recover,concurrent,blocked_owner",
    [
        pytest.param(True, False, False, False, id="failure"),
        pytest.param(False, False, False, False, id="success"),
        pytest.param(True, True, False, False, id="recovery"),
        pytest.param(False, False, True, False, id="single-flight"),
        pytest.param(False, False, True, True, id="blocked-owner"),
    ],
)
def test_provider_config_marks_cached_models_stale_only_when_live_refresh_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    discovery_fails: bool,
    recover: bool,
    concurrent: bool,
    blocked_owner: bool,
) -> None:
    """Only a failed live refresh marks the workspace's model mapping stale."""
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState
    from tests._helpers.providers import isolate_provider_resolution

    config_home = isolate_provider_resolution(monkeypatch, tmp_path / "config")
    (config_home / "config.yaml").write_text(
        "providers:\n  workspace:\n    kind: databricks\n"
        "    profile: test-profile\n    default: true\n"
    )
    workspace_state = UcodeWorkspaceState(
        workspace_url="https://example.databricks.com",
        claude_models={"opus": "system.ai.claude-opus-4-8"},
        agents={
            "claude": UcodeAgentState(
                model="system.ai.claude-opus-4-8",
                base_url="https://example.databricks.com/ai-gateway/anthropic",
                auth_command="printf token",
            )
        },
    )
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.get_workspace_url_for_profile",
        lambda profile: "https://example.databricks.com",
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ucode_state.read_ucode_state",
        lambda workspace_url: workspace_state,
    )
    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
        lambda profile: SimpleNamespace(host="https://example.databricks.com", token="token"),
    )

    now = 0.0
    monkeypatch.setattr(claude_native.time, "monotonic", lambda: now)
    if blocked_owner:
        monkeypatch.setattr(claude_native, "_LIVE_DISCOVERY_WAIT_TIMEOUT_S", 0.01, raising=False)
    requests: list[httpx.Request] = []
    started, release = threading.Event(), threading.Event()

    def _send(_client: httpx.Client, request: httpx.Request, **_kwargs: Any) -> httpx.Response:
        requests.append(request)
        model = "system.ai.claude-opus-4-8"
        if concurrent and len(requests) == 1:
            started.set()
            assert release.wait(5)
        elif blocked_owner:
            model = "system.ai.claude-opus-5"
        if discovery_fails:
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(
            200,
            request=request,
            json={"model_services": [{"name": model}]},
        )

    monkeypatch.setattr(httpx.Client, "send", _send)

    if concurrent:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(claude_native.resolve_native_claude_config, spec=None)
            assert started.wait(5)
            second = pool.submit(claude_native.resolve_native_claude_config, spec=None)
            try:
                if blocked_owner:
                    stale = second.result(timeout=1)
                    assert stale is not None and stale.catalog_stale
                    assert stale.model == "system.ai.claude-opus-4-8"
                    assert len(requests) == 1
                    now = 60.0
                    recovered = claude_native.resolve_native_claude_config(spec=None)
                    assert recovered is not None and not recovered.catalog_stale
                    assert recovered.model == "system.ai.claude-opus-5"
                else:
                    with pytest.raises(TimeoutError):
                        second.result(timeout=0.1)
                    assert len(requests) == 1
            finally:
                release.set()
            config = first.result()
            if blocked_owner:
                with claude_native.reusing_live_claude_discovery(300.0):
                    assert claude_native.resolve_native_claude_config(spec=None) == recovered
                assert len(requests) == 4
            else:
                assert second.result() == config
    else:
        config = claude_native.resolve_native_claude_config(spec=None)

    assert config is not None
    assert config.catalog_stale is discovery_fails
    assert config.model == "system.ai.claude-opus-4-8"
    assert config.env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "system.ai.claude-opus-4-8"
    if recover:
        now = 59.0
        assert claude_native.resolve_native_claude_config(spec=None) == config
        assert len(requests) == 2
        now = 60.0
        discovery_fails = False
        recovered = claude_native.resolve_native_claude_config(spec=None)
        assert len(requests) == 4
        assert recovered is not None and not recovered.catalog_stale
        assert recovered.routable_models == ("system.ai.claude-opus-4-8",)


def _stage_cached_models_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route ucode config through a workspace whose live discovery fails."""
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    workspace_state = UcodeWorkspaceState(
        workspace_url="https://example.databricks.com",
        claude_models={"opus": "system.ai.claude-opus-4-8"},
        agents={
            "claude": UcodeAgentState(
                model="system.ai.claude-opus-4-8",
                base_url="https://example.databricks.com/ai-gateway/anthropic",
                auth_command="printf token",
            )
        },
    )
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.get_workspace_url_for_profile",
        lambda profile: "https://example.databricks.com",
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ucode_state.read_ucode_state",
        lambda workspace_url: workspace_state,
    )

    def _raise(profile: str | None) -> SimpleNamespace:
        raise OSError(
            "token-less profile; run `databricks auth login --profile test-profile` "
            "to refresh the OAuth session"
        )

    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
        _raise,
    )


def test_ucode_config_discovery_failure_warns_without_traceback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The cached-models fallback warns in one actionable line, frame-free."""
    _stage_cached_models_fallback(monkeypatch)

    with caplog.at_level(logging.WARNING, logger="omnigent.harnesses.claude_native.main"):
        config = claude_native._ucode_config_for_profile("test-profile")

    assert config is not None
    warning = next(
        r for r in caplog.records if "live Databricks model discovery failed" in r.getMessage()
    )
    assert not warning.exc_info, (
        "a recoverable cached-models fallback must not log a traceback at WARNING; "
        "host logging mirrors it to the user's terminal"
    )
    assert "databricks auth login --profile test-profile" in warning.getMessage()


def test_ucode_config_discovery_failure_keeps_frames_under_debug(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Debug logging retains the discovery-failure frames for post-mortem."""
    _stage_cached_models_fallback(monkeypatch)

    with caplog.at_level(logging.DEBUG, logger="omnigent.harnesses.claude_native.main"):
        config = claude_native._ucode_config_for_profile("test-profile")

    assert config is not None
    warning = next(
        r for r in caplog.records if "live Databricks model discovery failed" in r.getMessage()
    )
    assert warning.exc_info is not None and warning.exc_info[0] is OSError


def test_ucode_config_rejects_authoritative_empty_live_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful empty listing removes stale models instead of launching them."""
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    workspace_state = UcodeWorkspaceState(
        workspace_url="https://example.databricks.com",
        claude_models={"opus": "system.ai.claude-opus-4-8"},
        agents={
            "claude": UcodeAgentState(
                model="system.ai.claude-opus-4-8",
                base_url="https://example.databricks.com/ai-gateway/anthropic",
                auth_command="printf token",
            )
        },
    )
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.get_workspace_url_for_profile",
        lambda profile: "https://example.databricks.com",
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ucode_state.read_ucode_state",
        lambda workspace_url: workspace_state,
    )
    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
        lambda profile: SimpleNamespace(host="https://example.databricks.com", token="token"),
    )
    monkeypatch.setattr(
        "omnigent.models.databricks_model_discovery.discover_databricks_claude_catalog",
        lambda host, token: DatabricksClaudeCatalog(families={}, model_ids=()),
    )

    with pytest.raises(click.ClickException, match="exposes no Claude model services"):
        claude_native._ucode_config_for_profile("test-profile")


def test_ucode_config_for_profile_fails_loud_on_malformed_claude_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A selected malformed Claude ucode entry surfaces a setup error."""
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    workspace_state = UcodeWorkspaceState(
        workspace_url="https://example.databricks.com",
        agents={"claude": UcodeAgentState(auth_command="printf token")},
    )
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.get_workspace_url_for_profile",
        lambda profile: "https://example.databricks.com",
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ucode_state.read_ucode_state",
        lambda workspace_url: workspace_state,
    )

    with pytest.raises(click.ClickException, match="missing Claude base URL"):
        claude_native._ucode_config_for_profile("test-profile", refresh_models=False)


def test_attach_url_encodes_path_components() -> None:
    """Attach URLs preserve base paths and percent-encode ids."""
    url = claude_native._attach_url(
        "https://example.com/base/",
        "conv with space",
        "terminal/odd:id",
    )

    assert (
        url == "wss://example.com/base/v1/sessions/conv%20with%20space/"
        "resources/terminals/terminal%2Fodd%3Aid/attach"
    )


def test_materialized_session_spec_is_valid_terminal_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The generated bundled agent spec validates for Omnigent session creation.

    The session agent only exists so the Sessions API can create a
    normal session row; Claude itself is launched as a terminal
    resource after creation, not through this executor block.
    """
    # Pin the host shells so the declared terminals are deterministic
    # ($SHELL=bash → the default/first terminal is ``bash``).
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setenv("SHELL", "/bin/bash")
    path = claude_native._materialize_claude_agent_spec(tmp_path)

    raw = yaml.safe_load(path.read_text())
    assert raw["name"] == "claude-native-ui"
    assert raw["prompt"].startswith("Claude Code is running in the session terminal.")
    # ``context_window`` is the conservative pre-first-turn default;
    # the statusLine forwarder overrides it once the real number is
    # observed (see ``omnigent.harnesses.claude_native.status``).
    assert raw["executor"] == {"harness": "claude-native", "context_window": 200_000}
    # os_env block is required for the runner's filesystem APIs not
    # to 404 (see _require_os_env in omnigent/runner/app.py).
    assert raw["os_env"] == {
        "type": "caller_process",
        "cwd": ".",
        "sandbox": {"type": "none"},
    }
    spec = load_omnigent_yaml(path)
    assert spec.executor.type == "omnigent"
    assert spec.executor.config["harness"] == "claude-native"
    assert spec.os_env is not None
    # The native wrapper opts into the spawn-write surface so the
    # wrapped Claude Code can author agent configs and launch them as
    # child sessions; the bridge relay derives its tool set from this
    # spec via ToolManager, so a dropped flag silently removes
    # sys_session_create/send/close from the native CLI.
    assert raw["spawn"] is True
    assert spec.spawn is True
    # The native wrapper declares one terminal per installed shell so the
    # relay advertises the sys_terminal_* family to the wrapped Claude Code
    # (the relay gate is a non-empty ``terminals:`` block on this spec); a
    # dropped block silently removes the terminal tools from the native CLI.
    assert spec.terminals is not None
    assert spec.terminals["bash"].command == "bash"


def test_remote_run_preflights_local_claude_binary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``--server`` mode still requires a local Claude executable.

    ``--server`` only selects the AP/web UI/control plane. Claude
    itself is launched by the local runner, so the wrapper must fail
    before contacting the server when the local binary is missing.
    """
    called_remote = False

    def fake_which(command: str) -> str | None:
        """
        Report the fake Claude command as missing and tmux as present.

        :param command: Command name passed to ``shutil.which``.
        :returns: Fake executable path or ``None``.
        """
        if command == "missing-claude":
            return None
        if command == "tmux":
            return "/usr/bin/tmux"
        return f"/usr/bin/{command}"

    def fake_remote(
        base_url: str,
        spec_path: Path,
        *,
        session_id: str | None,
        claude_args: tuple[str, ...],
        command: str,
    ) -> None:
        """Record an unexpected remote launch attempt.

        :param base_url: Remote server URL.
        :param spec_path: Generated wrapper spec path.
        :param session_id: Optional session id.
        :param claude_args: Passthrough Claude arguments.
        :param command: Claude executable name.
        :returns: None.
        """
        nonlocal called_remote
        del base_url, spec_path, session_id, claude_args, command
        called_remote = True

    monkeypatch.setattr(claude_native.shutil, "which", fake_which)
    monkeypatch.setattr(claude_native, "_run_with_remote_server", fake_remote)

    with pytest.raises(click.ClickException, match="missing-claude"):
        claude_native.run_claude_native(
            server="https://example.com/",
            session_id="conv_abc",
            claude_args=("--resume", "claude-native"),
            command="missing-claude",
        )

    assert called_remote is False


def test_local_run_preflights_local_claude_binary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Local-server mode also requires a local Claude executable.

    The Omnigent server and web UI are local in this mode, but Claude is
    still launched by a local runner-owned terminal resource.
    """
    called_local = False

    def fake_which(command: str) -> str | None:
        """
        Report the fake Claude command as missing and tmux as present.

        :param command: Command name passed to ``shutil.which``.
        :returns: Fake executable path or ``None``.
        """
        if command == "missing-claude":
            return None
        if command == "tmux":
            return "/usr/bin/tmux"
        return f"/usr/bin/{command}"

    def fake_local(
        spec_path: Path,
        *,
        session_id: str | None,
        claude_args: tuple[str, ...],
        command: str,
    ) -> None:
        """
        Record an unexpected local launch attempt.

        :param spec_path: Generated wrapper spec path.
        :param session_id: Optional session id.
        :param claude_args: Passthrough Claude arguments.
        :param command: Claude executable name.
        :returns: None.
        """
        nonlocal called_local
        del spec_path, session_id, claude_args, command
        called_local = True

    monkeypatch.setattr(claude_native.shutil, "which", fake_which)
    monkeypatch.setattr(claude_native, "_run_with_local_server", fake_local)

    with pytest.raises(click.ClickException, match="missing-claude"):
        claude_native.run_claude_native(
            server=None,
            session_id=None,
            claude_args=(),
            command="missing-claude",
        )

    assert called_local is False


def test_run_preflights_local_tmux(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    The native wrapper fails before setup when local tmux is unavailable.

    This catches regressions where the wrapper would start a server or
    runner and only fail after terminal-resource launch.
    """

    def fake_which(command: str) -> str | None:
        """
        Report Claude as present and tmux as missing.

        :param command: Command name passed to ``shutil.which``.
        :returns: Fake executable path or ``None``.
        """
        if command == "tmux":
            return None
        return f"/usr/bin/{command}"

    monkeypatch.setattr(claude_native.shutil, "which", fake_which)

    with pytest.raises(click.ClickException, match="tmux"):
        claude_native.run_claude_native(
            server=None,
            session_id=None,
            claude_args=(),
            command="claude",
        )


def test_local_run_persists_launch_state_on_fresh_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    The local-server fresh-session path persists launch state.

    Both ``_run_with_local_server`` and ``_run_with_remote_server``
    carry the same ``_record_launch_for_fresh_session`` call site, so the
    duplicated block is easy to break in only one of the two
    when one is touched and the other isn't. This test pins the
    local variant; a copy-paste regression that forgets to wire
    the call there would surface here without affecting the remote
    test (and vice versa).
    """
    from omnigent.harnesses.claude_native.state import read_launch_state

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    spec_path = tmp_path / "claude.yaml"
    spec_path.write_text("name: claude-native-ui\nprompt: hi\n")
    opened: list[tuple[str, str, bool]] = []

    class _Proc:
        """Stub for the local server subprocess."""

        def poll(self) -> None:
            """Pretend the server is alive."""

    def fake_start_server(*args: object, **kwargs: object) -> Any:
        """Return a minimal server handle without spawning anything."""
        del args, kwargs
        return SimpleNamespace(
            proc=_Proc(),
            runner_id="runner_local",
            log_path=None,
        )

    async def fake_prepare(**kwargs: object) -> claude_native.PreparedClaudeTerminal:
        """Return a prepared terminal pointing at a freshly-minted conv id."""
        del kwargs
        return claude_native.PreparedClaudeTerminal(
            session_id="conv_local_fresh",
            terminal_id=claude_native.claude_terminal_resource_id(),
            bridge_dir=tmp_path / "bridge",
            reattached=False,
        )

    async def fake_attach(
        attach_url: str,
        *,
        headers: dict[str, str],
        terminal_gone_probe: object | None = None,
    ) -> bool:
        """Exit immediately so the attach loop returns."""
        del attach_url, headers, terminal_gone_probe
        return True

    monkeypatch.chdir(workspace)
    monkeypatch.setattr(
        "omnigent.host.local_server.reserve_local_server_port", lambda: (12345, None)
    )
    monkeypatch.setattr("omnigent.chat._start_local_server", fake_start_server)
    monkeypatch.setattr("omnigent.chat._stop_local_server", lambda server: None)
    monkeypatch.setattr("omnigent.chat._wait_for_server", lambda *a, **k: None)
    monkeypatch.setattr("omnigent.chat._bundle_agent", lambda path: b"bundle")
    monkeypatch.setattr(claude_native, "_prepare_claude_terminal", fake_prepare)
    monkeypatch.setattr(claude_native, "attach_local_terminal", fake_attach)
    monkeypatch.setattr(
        claude_native,
        "open_conversation_link_if_enabled",
        lambda **kwargs: opened.append(
            (
                kwargs["base_url"],
                kwargs["conversation_id"],
                kwargs["enabled"],
            )
        ),
    )

    claude_native._run_with_local_server(
        spec_path,
        session_id=None,
        resume_picker=False,
        claude_args=(),
        command="claude",
        auto_open_conversation=True,
    )

    state = read_launch_state("conv_local_fresh")
    assert state is not None, (
        "local-server fresh-session create did not persist launch state. "
        "The local variant of the call site is broken (or missing); the "
        "remote variant is exercised by a sibling test, so failing here "
        "narrows the regression to ``_run_with_local_server``."
    )
    assert state.working_directory == str(workspace.resolve()), (
        f"recorded cwd {state.working_directory!r} does not match the "
        f"workspace the wrapper ran in ({str(workspace.resolve())!r})."
    )
    captured = capsys.readouterr()
    web_ui = "Web UI: http://127.0.0.1:12345/c/conv_local_fresh"
    resume_hint = "Resume with: omnigent claude --resume conv_local_fresh"
    assert web_ui in captured.err
    assert resume_hint in captured.err
    assert captured.err.index(web_ui) < captured.err.index(resume_hint)
    assert opened == [("http://127.0.0.1:12345", "conv_local_fresh", True)]


def test_run_with_local_server_threads_raw_instructions_to_prepare_terminal_fresh(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    The real outer call site (``_run_with_local_server``) threads the
    wrapper spec's raw instructions all the way into ``_prepare_claude_terminal``
    on a FRESH session — with ``_prepare_claude_terminal`` itself REAL, not
    faked, so the outer-to-inner threading is what is exercised rather than a
    hand-supplied ``append_system_prompt``. Only ``_launch_claude_terminal``
    — one level further in — is faked here, to observe what the real
    ``_prepare_claude_terminal`` call actually forwards.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    spec_path = claude_native._materialize_claude_agent_spec(tmp_path)

    class _Proc:
        def poll(self) -> None:
            return None

    def fake_start_server(*args: object, **kwargs: object) -> Any:
        del args, kwargs
        return SimpleNamespace(proc=_Proc(), runner_id="runner_local", log_path=None)

    launch_kwargs: dict[str, Any] = {}

    async def _fake_create_session(
        _client: object,
        _bundle: bytes,
        *,
        bridge_id: str,
        claude_args: object = (),
        terminal_launch_args: object = None,
    ) -> str:
        del _client, _bundle, bridge_id, claude_args, terminal_launch_args
        return "conv_local_fresh_raw"

    async def _fake_bind_session_runner(*args: object, **kwargs: object) -> None:
        del args, kwargs

    async def _fake_launch_claude_terminal(
        _client: object,
        _session_id: str,
        _claude_args: tuple[str, ...],
        *,
        command: str,
        bridge_dir: Path,
        claude_config: object = None,
        append_system_prompt: str | None = None,
        allowed_tools: tuple[str, ...] = (),
    ) -> str:
        del _client, _session_id, _claude_args, command, bridge_dir, claude_config, allowed_tools
        launch_kwargs["append_system_prompt"] = append_system_prompt
        return "terminal_claude_main"

    async def fake_attach(
        attach_url: str, *, headers: dict[str, str], terminal_gone_probe: object | None = None
    ) -> bool:
        del attach_url, headers, terminal_gone_probe
        return True

    monkeypatch.chdir(workspace)
    monkeypatch.setattr(
        "omnigent.host.local_server.reserve_local_server_port", lambda: (12346, None)
    )
    monkeypatch.setattr("omnigent.chat._start_local_server", fake_start_server)
    monkeypatch.setattr("omnigent.chat._stop_local_server", lambda server: None)
    monkeypatch.setattr("omnigent.chat._wait_for_server", lambda *a, **k: None)
    monkeypatch.setattr("omnigent.chat._bundle_agent", lambda path: b"bundle")
    monkeypatch.setattr(claude_native, "_create_claude_session", _fake_create_session)
    monkeypatch.setattr(claude_native, "_bind_session_runner", _fake_bind_session_runner)
    monkeypatch.setattr(claude_native, "_launch_claude_terminal", _fake_launch_claude_terminal)
    monkeypatch.setattr(claude_native, "attach_local_terminal", fake_attach)
    monkeypatch.setattr(claude_native, "prepare_bridge_dir", lambda *a, **k: tmp_path / "bridge")
    monkeypatch.setattr(claude_native, "reset_transcript_forward_state", lambda bridge_dir: None)
    monkeypatch.setattr(claude_native, "open_conversation_link_if_enabled", lambda **kwargs: None)
    monkeypatch.setattr(claude_native, "_record_launch_for_fresh_session", lambda session_id: None)

    claude_native._run_with_local_server(
        spec_path,
        session_id=None,
        resume_picker=False,
        claude_args=(),
        command="claude",
        auto_open_conversation=False,
    )

    assert launch_kwargs.get("append_system_prompt") is not None
    assert (
        "Claude Code is running in the session terminal" in launch_kwargs["append_system_prompt"]
    )


def test_run_with_local_server_threads_raw_instructions_to_prepare_terminal_cold_resume(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Same as the fresh-session sibling, but for the COLD-RESUME branch: an
    existing session with no live terminal launches a NEW one (unlike hot
    reattach, which returns before ``_launch_claude_terminal`` is ever
    called) and must still receive the wrapper's raw instructions.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    spec_path = claude_native._materialize_claude_agent_spec(tmp_path)

    class _Proc:
        def poll(self) -> None:
            return None

    def fake_start_server(*args: object, **kwargs: object) -> Any:
        del args, kwargs
        return SimpleNamespace(proc=_Proc(), runner_id="runner_local", log_path=None)

    launch_kwargs: dict[str, Any] = {}

    async def _fake_find_running(_client: object, _session_id: str) -> str | None:
        return None

    async def _fake_fetch_labels(_client: object, _session_id: str) -> dict[str, str]:
        return {}

    async def _fake_resolve_cold_resume_args(_client: object, _session_id: str) -> tuple[str, ...]:
        return ("--resume", "claude-sid-cold")

    async def _fake_bind_session_runner(*args: object, **kwargs: object) -> None:
        del args, kwargs

    async def _fake_launch_claude_terminal(
        _client: object,
        _session_id: str,
        _claude_args: tuple[str, ...],
        *,
        command: str,
        bridge_dir: Path,
        claude_config: object = None,
        append_system_prompt: str | None = None,
        allowed_tools: tuple[str, ...] = (),
    ) -> str:
        del _client, _session_id, _claude_args, command, bridge_dir, claude_config, allowed_tools
        launch_kwargs["append_system_prompt"] = append_system_prompt
        return "terminal_claude_main"

    async def fake_attach(
        attach_url: str, *, headers: dict[str, str], terminal_gone_probe: object | None = None
    ) -> bool:
        del attach_url, headers, terminal_gone_probe
        return True

    monkeypatch.chdir(workspace)
    monkeypatch.setattr(
        "omnigent.host.local_server.reserve_local_server_port", lambda: (12347, None)
    )
    monkeypatch.setattr("omnigent.chat._start_local_server", fake_start_server)
    monkeypatch.setattr("omnigent.chat._stop_local_server", lambda server: None)
    monkeypatch.setattr("omnigent.chat._wait_for_server", lambda *a, **k: None)
    monkeypatch.setattr(claude_native, "_find_running_claude_terminal", _fake_find_running)
    monkeypatch.setattr(claude_native, "_fetch_claude_session_labels", _fake_fetch_labels)
    monkeypatch.setattr(claude_native, "_resolve_cold_resume_args", _fake_resolve_cold_resume_args)
    monkeypatch.setattr(claude_native, "_bind_session_runner", _fake_bind_session_runner)
    monkeypatch.setattr(claude_native, "_launch_claude_terminal", _fake_launch_claude_terminal)
    monkeypatch.setattr(claude_native, "attach_local_terminal", fake_attach)
    monkeypatch.setattr(claude_native, "prepare_bridge_dir", lambda *a, **k: tmp_path / "bridge")
    monkeypatch.setattr(claude_native, "reset_transcript_forward_state", lambda bridge_dir: None)
    monkeypatch.setattr(claude_native, "open_conversation_link_if_enabled", lambda **kwargs: None)

    claude_native._run_with_local_server(
        spec_path,
        session_id="conv_cold_resume_raw",
        resume_picker=False,
        claude_args=(),
        command="claude",
        auto_open_conversation=False,
    )

    assert launch_kwargs.get("append_system_prompt") is not None
    assert (
        "Claude Code is running in the session terminal" in launch_kwargs["append_system_prompt"]
    )


def test_local_resume_does_not_print_redundant_resume_hint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    ``omnigent claude --resume`` does not echo another resume prompt.

    The final hint is useful when a fresh launch creates a new
    conversation id. On an explicit resume, the user already supplied
    that id; printing the same prompt again creates persistent noise.
    """
    spec_path = tmp_path / "claude.yaml"
    spec_path.write_text("name: claude-native-ui\nprompt: hi\n", encoding="utf-8")

    class _Proc:
        """Stub for the local server subprocess."""

        def poll(self) -> None:
            """
            Pretend the server is alive.

            :returns: None.
            """

    def fake_start_server(*args: object, **kwargs: object) -> Any:
        """
        Return a minimal server handle without spawning anything.

        :param args: Positional startup args.
        :param kwargs: Keyword startup args.
        :returns: Fake local server handle.
        """
        del args, kwargs
        return SimpleNamespace(proc=_Proc(), runner_id="runner_local", log_path=None)

    async def fake_prepare(**kwargs: object) -> claude_native.PreparedClaudeTerminal:
        """
        Return a prepared terminal for the resumed conversation.

        :param kwargs: Terminal preparation kwargs.
        :returns: Prepared fake terminal.
        """
        del kwargs
        return claude_native.PreparedClaudeTerminal(
            session_id="conv_existing",
            terminal_id=claude_native.claude_terminal_resource_id(),
            bridge_dir=tmp_path / "bridge",
            reattached=False,
        )

    async def fake_attach(
        attach_url: str,
        *,
        headers: dict[str, str],
        terminal_gone_probe: object | None = None,
    ) -> bool:
        """
        Exit immediately so the attach loop returns.

        :param attach_url: Terminal attach URL.
        :param headers: Auth headers.
        :param terminal_gone_probe: Optional terminal-gone callback.
        :returns: ``True`` for user-requested exit.
        """
        del attach_url, headers, terminal_gone_probe
        return True

    monkeypatch.setattr(
        "omnigent.host.local_server.reserve_local_server_port", lambda: (12346, None)
    )
    monkeypatch.setattr("omnigent.chat._start_local_server", fake_start_server)
    monkeypatch.setattr("omnigent.chat._stop_local_server", lambda server: None)
    monkeypatch.setattr("omnigent.chat._wait_for_server", lambda *a, **k: None)
    monkeypatch.setattr(claude_native, "_prepare_claude_terminal", fake_prepare)
    monkeypatch.setattr(claude_native, "attach_local_terminal", fake_attach)

    claude_native._run_with_local_server(
        spec_path,
        session_id="conv_existing",
        resume_picker=False,
        claude_args=(),
        command="claude",
    )

    captured = capsys.readouterr()
    assert "Web UI: http://127.0.0.1:12346/c/conv_existing" in captured.err
    assert "Resume with:" not in captured.err


def test_remote_daemon_run_attaches_without_cli_forwarder(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Daemon-routed ``omnigent claude`` leaves forwarding to the runner.

    The daemon path launches a runner, the runner auto-creates the
    Claude terminal, and that auto-create starts the transcript
    forwarder. The CLI should only attach to tmux/WebSocket. If this
    call site omits ``run_transcript_forwarder=False``, the CLI starts a
    second forwarder on the same bridge and every transcript item is
    posted to Omnigent twice.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temporary directory for the generated spec and bridge.
    :returns: None.
    """
    spec_path = tmp_path / "claude.yaml"
    spec_path.write_text("name: claude-native-ui\nprompt: hi\n", encoding="utf-8")
    captured_attach: dict[str, Any] = {}
    recorded_launches: list[str] = []
    host_identity_loads: list[str] = []

    async def fake_prepare(**kwargs: object) -> claude_native.PreparedClaudeTerminal:
        """
        Return a runner-owned prepared terminal.

        :param kwargs: Daemon preparation kwargs.
        :returns: Prepared fake terminal using a session-keyed bridge.
        """
        assert kwargs["host_id"] == "host_test"
        assert kwargs["workspace"] == str(Path.cwd().resolve())
        assert isinstance(kwargs["startup_progress"], RunnerStartupProgress)
        return claude_native.PreparedClaudeTerminal(
            session_id="conv_daemon",
            terminal_id=claude_native.claude_terminal_resource_id(),
            bridge_dir=tmp_path / "bridge",
            reattached=False,
            tmux_socket="/tmp/claude.sock",
            tmux_target="claude:main",
        )

    async def fake_attach_with_forwarder_switch(**kwargs: object) -> claude_native._AttachOutcome:
        """
        Capture attach-helper kwargs without starting an attach loop.

        :param kwargs: Arguments passed to
            :func:`_attach_with_transcript_forwarder`.
        :returns: ``EXITED`` so the remote runner path completes.
        """
        captured_attach.update(kwargs)
        return claude_native._AttachOutcome.EXITED

    monkeypatch.setattr("omnigent.chat._bundle_agent", lambda path: b"bundle")
    monkeypatch.setattr(
        "omnigent.chat._remote_headers",
        lambda server_url=None, **_kw: {"Authorization": "Bearer tok"},
    )
    monkeypatch.setattr("omnigent.chat._server_auth", lambda server_url=None, **_kw: None)
    monkeypatch.setattr("omnigent.cli._ensure_host_daemon", lambda base_url: None)

    def fake_host_identity() -> SimpleNamespace:
        host_identity_loads.append("host_test")
        return SimpleNamespace(host_id="host_test")

    monkeypatch.setattr(
        "omnigent.host.identity.load_or_create_host_identity",
        fake_host_identity,
    )
    monkeypatch.setattr(claude_native, "_prepare_claude_terminal_via_daemon", fake_prepare)
    monkeypatch.setattr(
        claude_native,
        "_attach_with_transcript_forwarder",
        fake_attach_with_forwarder_switch,
    )
    monkeypatch.setattr(
        claude_native,
        "_record_launch_for_fresh_session",
        lambda session_id: recorded_launches.append(session_id),
    )
    monkeypatch.setattr(claude_native, "echo_native_resume_hint", lambda **kwargs: None)
    monkeypatch.setattr(
        claude_native,
        "open_conversation_link_if_enabled",
        lambda **kwargs: None,
    )

    claude_native._run_with_remote_server(
        "https://example.com",
        spec_path,
        session_id=None,
        resume_picker=False,
        claude_args=("--allowedTools", "Read"),
    )

    assert recorded_launches == ["conv_daemon"]
    assert captured_attach["run_transcript_forwarder"] is False, (
        "daemon-owned Claude sessions must not start a CLI transcript "
        "forwarder; the runner already owns the forwarder and a second "
        "tailer duplicates every web chat message"
    )
    # The launch reads the host identity once and reuses it for the daemon prepare and reconnects.
    assert host_identity_loads == ["host_test"]


@pytest.mark.asyncio
async def test_prepare_daemon_terminal_reports_progress_steps(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Daemon-routed startup surfaces each long wait to the user.

    The user-visible failure mode is silence until ``tmux attach``.
    This test pins the small set of user-facing milestones shown while
    the CLI creates the session, waits for the runner, and waits for the
    runner-owned Claude terminal. Regressing to internal labels or
    silence makes this test fail.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temporary directory for fake tmux metadata.
    :returns: None.
    """
    updates: list[str] = []
    startup_events: list[tuple[str, str | None]] = []
    progress = RunnerStartupProgress(update=updates.append)

    def capture_startup_event(
        event: str,
        *,
        session_id: str | None = None,
        exit_code: int | None = None,
    ) -> None:
        del exit_code
        startup_events.append((event, session_id))

    async def fake_create_session(
        client: object,
        bundle: bytes,
        *,
        bridge_id: str | None,
        claude_args: tuple[str, ...] = (),
        terminal_launch_args: list[str] | None = None,
        project_id: str | None = None,
    ) -> str:
        """
        Return a fresh session id and assert persisted launch args.

        :param client: HTTP client created by the prepare helper.
        :param bundle: Bundled agent bytes.
        :param bridge_id: Bridge label requested by the caller.
        :param claude_args: Launch args the effort stamp reads.
        :param terminal_launch_args: Claude launch args persisted on
            the session for the runner to apply.
        :param project_id: Project the launch files the session in.
        :returns: Fixed conversation id.
        """
        del client
        assert bundle == b"bundle"
        assert bridge_id is None
        assert claude_args == ("--print", "hi")
        assert terminal_launch_args == ["--print", "hi"]
        assert project_id == "proj_factory"
        return "conv_daemon_progress"

    async def fake_wait_for_host_online(
        client: object,
        host_id: str,
        *,
        timeout_s: float,
    ) -> None:
        """
        Pretend the daemon host is already online.

        :param client: HTTP client created by the prepare helper.
        :param host_id: Host id under test.
        :param timeout_s: Timeout supplied by production.
        :returns: None.
        """
        del client, timeout_s
        assert host_id == "host_progress"

    async def fake_launch_or_reuse_runner(
        client: object,
        *,
        host_id: str,
        session_id: str,
        workspace: str,
        fresh: bool = False,
    ) -> str:
        """
        Return the runner id that production should wait on.

        :param client: HTTP client created by the prepare helper.
        :param host_id: Host id under test.
        :param session_id: Created conversation id.
        :param workspace: Workspace path requested for the runner.
        :returns: Fixed runner id.
        """
        del client
        assert host_id == "host_progress"
        assert session_id == "conv_daemon_progress"
        assert workspace == "/workspace"
        return "runner_progress"

    async def fake_wait_for_runner_online(
        client: object,
        runner_id: str,
        *,
        timeout_s: float,
    ) -> None:
        """
        Pretend the daemon-spawned runner is online.

        :param client: HTTP client created by the prepare helper.
        :param runner_id: Runner id under test.
        :param timeout_s: Timeout supplied by production.
        :returns: None.
        """
        del client, timeout_s
        assert runner_id == "runner_progress"

    async def fake_wait_for_terminal_ready(
        client: object,
        session_id: str,
        *,
        timeout_s: float,
    ) -> str:
        """
        Return the Claude terminal id once the wait phase is reached.

        :param client: HTTP client created by the prepare helper.
        :param session_id: Created conversation id.
        :param timeout_s: Timeout supplied by production.
        :returns: Fixed terminal id.
        """
        del client, timeout_s
        assert session_id == "conv_daemon_progress"
        return claude_native.claude_terminal_resource_id()

    async def fake_read_tmux(
        client: object,
        session_id: str,
    ) -> claude_native._ClaudeTerminalTmux:
        """
        Return local tmux metadata for direct attach.

        :param client: HTTP client created by the prepare helper.
        :param session_id: Created conversation id.
        :returns: Fake tmux coordinates.
        """
        del client
        assert session_id == "conv_daemon_progress"
        return claude_native._ClaudeTerminalTmux(
            socket=tmp_path / "tmux.sock",
            target="claude:main",
        )

    monkeypatch.setattr(claude_native, "_create_claude_session", fake_create_session)
    monkeypatch.setattr(claude_native, "record_startup_event", capture_startup_event)
    monkeypatch.setattr(claude_native, "wait_for_host_online", fake_wait_for_host_online)
    monkeypatch.setattr(
        claude_native,
        "launch_or_reuse_daemon_runner",
        fake_launch_or_reuse_runner,
    )
    monkeypatch.setattr(claude_native, "wait_for_runner_online", fake_wait_for_runner_online)
    monkeypatch.setattr(
        claude_native,
        "_wait_for_claude_terminal_ready",
        fake_wait_for_terminal_ready,
    )
    monkeypatch.setattr(claude_native, "_read_claude_terminal_tmux", fake_read_tmux)

    prepared = await claude_native._prepare_claude_terminal_via_daemon(
        base_url="https://example.com",
        headers={},
        session_id=None,
        session_bundle=b"bundle",
        claude_args=("--resume", "-r", "--resume", "-r", "abc", "--print", "hi"),
        host_id="host_progress",
        workspace="/workspace",
        startup_progress=progress,
        project_id="proj_factory",
    )

    assert prepared.session_id == "conv_daemon_progress"
    assert prepared.terminal_id == claude_native.claude_terminal_resource_id()
    assert prepared.tmux_socket == tmp_path / "tmux.sock"
    assert prepared.tmux_target == "claude:main"
    assert updates == [
        "Creating Claude session...",
        "Starting runner...",
        "Starting Claude terminal...",
        "Claude terminal ready.",
    ]
    assert startup_events == [
        ("runner_requested", "conv_daemon_progress"),
        ("session_runner_bound", None),
        ("runner_connected", None),
        ("terminal_available", "conv_daemon_progress"),
    ]


@pytest.mark.asyncio
async def test_attach_profiles_direct_tmux_handoff(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Startup profiling marks the direct tmux attach handoff.

    The user's slow-start symptom is "nothing opens until tmux attach";
    this test pins the final foreground marks before the wrapper gives
    control to tmux. If the profiler is no longer passed into
    ``_attach_with_transcript_forwarder`` or the direct-tmux branch,
    these assertions fail.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temporary directory for bridge and socket paths.
    :returns: None.
    """
    stream = io.StringIO()
    clock_values = iter([0.0, 0.1, 0.3])
    profiler = StartupProfiler(
        name="omnigent claude",
        enabled=True,
        clock=lambda: next(clock_values),
        stream=stream,
    )
    socket = tmp_path / "tmux.sock"
    socket.write_text("")
    prepared = claude_native.PreparedClaudeTerminal(
        session_id="conv_tmux",
        terminal_id=claude_native.claude_terminal_resource_id(),
        bridge_dir=tmp_path / "bridge",
        reattached=True,
        tmux_socket=socket,
        tmux_target="main",
    )

    async def fake_direct_tmux(
        socket_path: Path,
        tmux_target: str,
        *,
        startup_profiler: StartupProfiler | None = None,
    ) -> claude_native._AttachOutcome:
        """
        Record the direct attach path without spawning tmux.

        :param socket_path: Tmux socket path.
        :param tmux_target: Tmux target.
        :param startup_profiler: Startup profiler passed through by
            the attach helper.
        :returns: ``DETACHED`` so no cleanup close runs.
        """
        assert socket_path == socket
        assert tmux_target == "main"
        assert startup_profiler is profiler
        return claude_native._AttachOutcome.DETACHED

    monkeypatch.setattr(claude_native, "_can_attach_direct_tmux", lambda prepared: True)
    monkeypatch.setattr(claude_native, "_attach_direct_tmux", fake_direct_tmux)

    outcome = await claude_native._attach_with_transcript_forwarder(
        base_url="https://example.com",
        headers={},
        prepared=prepared,
        agent_name=claude_native._AGENT_NAME,
        attach_url="ws://example.invalid/attach",
        attach=lambda *_args, **_kwargs: None,
        run_transcript_forwarder=False,
        startup_profiler=profiler,
    )

    assert outcome is claude_native._AttachOutcome.DETACHED
    output = stream.getvalue()
    assert "transcript forwarder skipped" in output
    assert "opening direct tmux attach - target=main" in output
    assert "opening websocket terminal attach" not in output


@pytest.mark.asyncio
async def test_attach_marks_terminal_stopped_on_exit_when_launched(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Wrapper-launched Claude terminals are explicitly stopped on exit.

    Web clients otherwise see a phantom live terminal until the AP
    server's runner-disconnect signaling catches up. The wrapper issues
    a best-effort DELETE so the resource flips to stopped synchronously.
    Failure of this test would mean the DoD (Claude-exit cleanup) is
    no longer met for `--server` mode.
    """
    close_calls: list[dict[str, str]] = []

    async def fake_close(
        *, base_url: str, headers: dict[str, str], session_id: str, terminal_id: str
    ) -> None:
        """
        Record cleanup args without issuing a real DELETE.

        :param base_url: Omnigent base URL passed to the cleanup helper.
        :param headers: Auth headers passed to the cleanup helper.
        :param session_id: Session id being cleaned up.
        :param terminal_id: Terminal resource id being closed.
        :returns: None.
        """
        del headers
        close_calls.append(
            {
                "base_url": base_url,
                "session_id": session_id,
                "terminal_id": terminal_id,
            }
        )

    async def fake_attach(attach_url: str, *, headers: dict[str, str]) -> bool:
        """
        Return immediately so the finally block runs.

        :param attach_url: Terminal WebSocket URL.
        :param headers: Auth headers.
        :returns: ``True`` to simulate a user-initiated exit.
        """
        del attach_url, headers
        return True

    async def fake_forward(**kwargs: object) -> None:
        """
        No-op transcript forwarder; cancelled in the finally block.

        :param kwargs: Forwarder kwargs.
        :returns: None.
        """
        del kwargs
        await asyncio.sleep(3600)

    monkeypatch.setattr(claude_native, "_close_claude_terminal", fake_close)
    monkeypatch.setattr(claude_native, "supervise_forwarder", fake_forward)

    prepared = claude_native.PreparedClaudeTerminal(
        session_id="conv_abc",
        terminal_id=claude_native.claude_terminal_resource_id(),
        bridge_dir=tmp_path / "bridge",
        reattached=False,
    )
    await claude_native._attach_with_transcript_forwarder(
        base_url="https://example.com",
        headers={"Authorization": "Bearer tok"},
        prepared=prepared,
        agent_name=claude_native._AGENT_NAME,
        attach_url="wss://example.com/attach",
        attach=fake_attach,
    )

    assert close_calls == [
        {
            "base_url": "https://example.com",
            "session_id": "conv_abc",
            "terminal_id": claude_native.claude_terminal_resource_id(),
        }
    ]


@pytest.mark.asyncio
async def test_attach_runs_cleanup_even_when_forwarder_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Forwarder crashes don't skip the AP-side terminal stop call.

    The forwarder tails a JSONL transcript and POSTs items to AP;
    real-world failure modes (corrupt JSONL, file-system error, an
    uncaught exception in the parser) raise non-``CancelledError``
    exceptions out of the shutdown ``await forwarder``. If the cleanup
    block re-raised them, ``_close_claude_terminal`` would be skipped
    and the web UI would show a phantom live terminal after the wrapper
    exits — contradicting the DoD. The implementation must log the
    forwarder crash and still issue the DELETE.
    """
    close_calls: list[str] = []

    async def fake_close(
        *, base_url: str, headers: dict[str, str], session_id: str, terminal_id: str
    ) -> None:
        """
        Record that cleanup ran despite the forwarder fault.

        :param base_url: Omnigent base URL.
        :param headers: Auth headers.
        :param session_id: Session id being cleaned up.
        :param terminal_id: Terminal resource id being closed.
        :returns: None.
        """
        del base_url, headers, session_id, terminal_id
        close_calls.append("called")

    async def fake_attach(attach_url: str, *, headers: dict[str, str]) -> bool:
        """
        Return immediately so the finally block runs.

        :param attach_url: Terminal WebSocket URL.
        :param headers: Auth headers.
        :returns: ``True`` to simulate a user-initiated exit.
        """
        del attach_url, headers
        return True

    async def crashing_forward(**kwargs: object) -> None:
        """
        Raise the kind of non-cancel exception a corrupt transcript yields.

        :param kwargs: Forwarder kwargs.
        :raises OSError: Always, to exercise the cleanup fallback.
        """
        del kwargs
        raise OSError("transcript file unreadable")

    monkeypatch.setattr(claude_native, "_close_claude_terminal", fake_close)
    monkeypatch.setattr(claude_native, "supervise_forwarder", crashing_forward)

    prepared = claude_native.PreparedClaudeTerminal(
        session_id="conv_abc",
        terminal_id=claude_native.claude_terminal_resource_id(),
        bridge_dir=tmp_path / "bridge",
        reattached=False,
    )

    # Must not raise — the OSError from the forwarder is logged and
    # cleanup proceeds.
    await claude_native._attach_with_transcript_forwarder(
        base_url="https://example.com",
        headers={"Authorization": "Bearer tok"},
        prepared=prepared,
        agent_name=claude_native._AGENT_NAME,
        attach_url="wss://example.com/attach",
        attach=fake_attach,
    )

    assert close_calls == ["called"]


@pytest.mark.asyncio
async def test_attach_skips_terminal_close_when_reattached(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Reattached terminals are owned by their launching invocation.

    A second wrapper that simply joins an existing terminal must not
    issue a stop on exit — that would tear down the terminal under
    the launcher's feet. Failure here would let `--session` reattach
    + clean exit silently kill the launcher's live Claude session.
    """
    close_calls: list[str] = []

    async def fake_close(**kwargs: object) -> None:
        """
        Record any cleanup call; reattach mode should pass none.

        :param kwargs: Cleanup kwargs.
        :returns: None.
        """
        del kwargs
        close_calls.append("called")

    async def fake_attach(attach_url: str, *, headers: dict[str, str]) -> bool:
        """
        Return immediately so the finally block runs.

        :param attach_url: Terminal WebSocket URL.
        :param headers: Auth headers.
        :returns: ``True`` to simulate a user-initiated exit.
        """
        del attach_url, headers
        return True

    async def fake_forward(**kwargs: object) -> None:
        """
        No-op transcript forwarder; cancelled in the finally block.

        :param kwargs: Forwarder kwargs.
        :returns: None.
        """
        del kwargs
        await asyncio.sleep(3600)

    monkeypatch.setattr(claude_native, "_close_claude_terminal", fake_close)
    monkeypatch.setattr(claude_native, "supervise_forwarder", fake_forward)

    prepared = claude_native.PreparedClaudeTerminal(
        session_id="conv_abc",
        terminal_id=claude_native.claude_terminal_resource_id(),
        bridge_dir=tmp_path / "bridge",
        reattached=True,
    )
    await claude_native._attach_with_transcript_forwarder(
        base_url="https://example.com",
        headers={},
        prepared=prepared,
        agent_name=claude_native._AGENT_NAME,
        attach_url="wss://example.com/attach",
        attach=fake_attach,
    )

    assert close_calls == []


@pytest.mark.asyncio
async def test_attach_can_skip_transcript_forwarder(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Runner-owned launches attach without starting a second forwarder.

    The daemon path starts the Claude terminal inside the runner, and
    ``_auto_create_claude_terminal`` starts the transcript forwarder
    there. If the CLI attach process starts another forwarder on the
    same bridge, both tailers POST the same transcript items and the web
    UI renders duplicated user and assistant messages.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temporary directory used for the fake bridge.
    :returns: None.
    """

    async def fail_forwarder(**kwargs: object) -> None:
        """
        Fail if this attach process tries to own transcript forwarding.

        :param kwargs: Forwarder kwargs that should never be supplied.
        :returns: Never returns when called.
        :raises AssertionError: Always, if the forbidden forwarder starts.
        """
        raise AssertionError(f"unexpected CLI transcript forwarder: {kwargs!r}")

    async def fake_attach(attach_url: str, *, headers: dict[str, str]) -> bool:
        """
        Return immediately so the attach helper reaches cleanup.

        :param attach_url: Terminal WebSocket URL.
        :param headers: WebSocket headers.
        :returns: ``True`` to simulate a user-requested exit.
        """
        assert attach_url.endswith(
            "/v1/sessions/conv_abc/resources/terminals/terminal_claude_main/attach"
        )
        assert headers == {"Authorization": "Bearer tok"}
        return True

    monkeypatch.setattr(claude_native, "supervise_forwarder", fail_forwarder)

    prepared = claude_native.PreparedClaudeTerminal(
        session_id="conv_abc",
        terminal_id=claude_native.claude_terminal_resource_id(),
        bridge_dir=tmp_path / "bridge",
        reattached=True,
    )
    await claude_native._attach_with_transcript_forwarder(
        base_url="https://example.com",
        headers={"Authorization": "Bearer tok"},
        prepared=prepared,
        agent_name=claude_native._AGENT_NAME,
        attach_url="wss://example.com/attach",
        attach=fake_attach,
        run_transcript_forwarder=False,
    )


@pytest.mark.asyncio
async def test_prepare_reattaches_existing_claude_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Existing running ``claude/main`` terminals are reused before bind.

    If this regresses, a second ``omnigent claude --session`` can
    rebind the session to a new local runner and launch a duplicate
    terminal instead of attaching to the live one.
    """
    calls: list[str] = []
    startup_events: list[tuple[str, str | None]] = []

    def capture_startup_event(
        event: str,
        *,
        session_id: str | None = None,
        exit_code: int | None = None,
    ) -> None:
        del exit_code
        startup_events.append((event, session_id))

    async def fake_find(client: object, session_id: str) -> str | None:
        """
        Return the existing terminal and record lookup order.

        :param client: HTTP client created by the prepare helper.
        :param session_id: Existing session id.
        :returns: Existing terminal id.
        """
        del client
        calls.append(f"find:{session_id}")
        return claude_native.claude_terminal_resource_id()

    async def fail_bind(client: object, session_id: str, runner_id: str) -> None:
        """
        Fail if prepare tries to rebind a session with a live terminal.

        :param client: HTTP client created by the prepare helper.
        :param session_id: Existing session id.
        :param runner_id: Candidate runner id.
        :returns: None.
        """
        del client
        raise AssertionError(f"unexpected bind {session_id} to {runner_id}")

    async def fail_launch(
        client: object,
        session_id: str,
        claude_args: tuple[str, ...],
        *,
        command: str,
        bridge_dir: Path,
    ) -> str:
        """
        Fail if prepare tries to launch a duplicate terminal.

        :param client: HTTP client created by the prepare helper.
        :param session_id: Existing session id.
        :param claude_args: Claude CLI args.
        :param command: Claude executable.
        :param bridge_dir: Native Claude bridge directory.
        :returns: Never returns.
        """
        del client, claude_args, bridge_dir
        raise AssertionError(f"unexpected launch {session_id} using {command}")

    async def fake_fetch_labels(_client: object, _session_id: str) -> dict[str, str]:
        """
        Return the bridge label for the existing session.

        :param _client: HTTP client created by the prepare helper.
        :param _session_id: Existing session id.
        :returns: Labels containing the bridge id.
        """
        return {"omnigent.claude_native.bridge_id": "bridge_abc"}

    monkeypatch.setattr(claude_native, "_find_running_claude_terminal", fake_find)
    monkeypatch.setattr(claude_native, "record_startup_event", capture_startup_event)
    monkeypatch.setattr(claude_native, "_bind_session_runner", fail_bind)
    monkeypatch.setattr(claude_native, "_launch_claude_terminal", fail_launch)
    monkeypatch.setattr(claude_native, "_fetch_claude_session_labels", fake_fetch_labels)

    result = await claude_native._prepare_claude_terminal(
        base_url="https://example.com",
        headers={},
        session_id="conv_abc",
        runner_id="runner_new",
        session_bundle=None,
        claude_args=(),
        command="claude",
    )

    assert result == claude_native.PreparedClaudeTerminal(
        session_id="conv_abc",
        terminal_id=claude_native.claude_terminal_resource_id(),
        bridge_dir=claude_native.bridge_dir_for_bridge_id("bridge_abc"),
        reattached=True,
    )
    assert calls == ["find:conv_abc"]
    assert startup_events == [
        ("session_resolved", "conv_abc"),
        ("terminal_available", "conv_abc"),
    ]


@pytest.mark.asyncio
async def test_find_running_claude_terminal_reads_resource_endpoint() -> None:
    """
    Reattach lookup addresses the deterministic terminal resource id.

    The helper must use the session resource endpoint rather than
    issuing a create request, otherwise lookup itself could duplicate
    ``claude/main``.
    """
    requested_urls: list[str] = []
    terminal_id = claude_native.claude_terminal_resource_id()

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Return one running Claude terminal resource.

        :param request: Incoming mock HTTP request.
        :returns: Mock Omnigent response.
        """
        requested_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "id": terminal_id,
                "type": "terminal",
                "metadata": {"running": True},
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        found = await claude_native._find_running_claude_terminal(client, "conv with space")

    assert found == terminal_id
    assert requested_urls == [
        "https://example.com/v1/sessions/conv%20with%20space"
        "/resources/terminals/terminal_claude_main"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [404, 409, 502, 503])
async def test_find_running_claude_terminal_miss_statuses_relaunch(
    status_code: int,
) -> None:
    """
    Missing or unavailable prior runners cause a deterministic relaunch.

    :param status_code: HTTP status returned by the Omnigent resource lookup.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Return a reattach miss response.

        :param request: Incoming mock HTTP request.
        :returns: Mock Omnigent response.
        """
        del request
        return httpx.Response(status_code, json={"error": {"message": "not attachable"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        found = await claude_native._find_running_claude_terminal(client, "conv_abc")

    assert found is None


@pytest.mark.asyncio
async def test_terminal_ready_wait_surfaces_recorded_launch_failure() -> None:
    """
    A dead launch fails the wait fast with the runner's recorded cause.

    When ``claude`` exits at startup (e.g. it rejects its argv), the
    terminal never comes up but the runner persists an error item with
    the captured pane output. The wait must raise that real cause
    promptly instead of burning the full timeout and reporting only a
    generic "did not create the Claude terminal" message — the failure
    mode where the user's TTY hides the actual error in the runner log.
    """
    items_calls = 0
    recorded_cause = (
        "Claude Code exited during startup.\n\nLast captured terminal output:\n"
        "Error: Invalid MCP configuration:\nMCP config file not found: /work/hello"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal items_calls
        if request.url.path.endswith("/items"):
            items_calls += 1
            if items_calls == 1:
                # Baseline read before the launch failure lands.
                return httpx.Response(200, json={"data": []})
            return httpx.Response(
                200,
                json={"data": [{"id": "item_err_1", "type": "error", "message": recorded_cause}]},
            )
        # The terminal resource never appears.
        return httpx.Response(404, json={"error": {"message": "not found"}})

    transport = httpx.MockTransport(handler)
    started = asyncio.get_event_loop().time()
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        with pytest.raises(click.ClickException) as excinfo:
            await claude_native._wait_for_claude_terminal_ready(client, "conv_abc", timeout_s=5.0)
    elapsed = asyncio.get_event_loop().time() - started

    assert "could not start the Claude terminal" in excinfo.value.message
    assert "MCP config file not found" in excinfo.value.message
    # Fail-fast, not at the deadline: the cause was visible on the first
    # polls, so the wait must not sit out the timeout.
    assert elapsed < 2.0


@pytest.mark.asyncio
async def test_terminal_ready_wait_ignores_stale_error_items() -> None:
    """
    An error persisted before the wait began does not abort the launch.

    A resumed session may carry an old failure item; that is not this
    launch's outcome, so the wait keeps polling and times out with the
    generic message rather than blaming the stale error.
    """
    stale = {"id": "item_err_old", "type": "error", "message": "an earlier failure"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/items"):
            return httpx.Response(200, json={"data": [stale]})
        return httpx.Response(404, json={"error": {"message": "not found"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        with pytest.raises(click.ClickException) as excinfo:
            await claude_native._wait_for_claude_terminal_ready(client, "conv_abc", timeout_s=0.3)

    assert "did not create the Claude terminal" in excinfo.value.message
    assert "an earlier failure" not in excinfo.value.message


# ── same-machine tmux attach (Phase 4) ─────────────────────


def _make_fake_tmux(directory: Path) -> None:
    """
    Create an executable ``tmux`` stub in *directory*.

    Lets a test make ``shutil.which("tmux")`` resolve deterministically
    by putting *directory* on ``PATH`` — without depending on whether a
    real tmux is installed, and without clobbering the ``shutil``
    module singleton.

    :param directory: Directory to drop the stub into.
    """
    exe = directory / "tmux"
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)


@pytest.mark.asyncio
async def test_read_claude_terminal_tmux_parses_metadata() -> None:
    """
    The tmux coordinates come straight from the terminal resource
    metadata.

    Proves the socket string is wrapped to a ``Path`` and the target is
    carried through. If the runner stopped advertising these (or the
    key names drift), the parse would yield ``None`` and the CLI would
    silently lose the direct-attach fast path — falling back to the
    WebSocket relay the feature is meant to avoid.
    """
    terminal_id = claude_native.claude_terminal_resource_id()

    def handler(request: httpx.Request) -> httpx.Response:
        """Return one running Claude terminal with tmux coordinates."""
        del request
        return httpx.Response(
            200,
            json={
                "id": terminal_id,
                "type": "terminal",
                "metadata": {
                    "running": True,
                    "tmux_socket": "/tmp/omnigent-501/claude/tmux.sock",
                    "tmux_target": "main",
                },
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        result = await claude_native._read_claude_terminal_tmux(client, "conv_abc")

    assert result.socket == Path("/tmp/omnigent-501/claude/tmux.sock")
    assert result.target == "main"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        # 404: terminal resource not found.
        httpx.Response(404, json={}),
        # 200 but no metadata block at all.
        httpx.Response(200, json={"id": "terminal_claude_main", "type": "terminal"}),
        # 200 with metadata but no tmux keys (e.g. a non-tmux backend).
        httpx.Response(
            200,
            json={"id": "terminal_claude_main", "type": "terminal", "metadata": {"running": True}},
        ),
    ],
    ids=["not-found", "no-metadata", "metadata-without-tmux"],
)
async def test_read_claude_terminal_tmux_unavailable(response: httpx.Response) -> None:
    """
    Any miss yields ``(None, None)`` so the caller takes the WS path.

    A non-``(None, None)`` result on these inputs would mean the helper
    fabricated coordinates and the CLI would try to attach to a tmux
    socket that doesn't exist.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        """Return the parametrized miss response."""
        del request
        return response

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        result = await claude_native._read_claude_terminal_tmux(client, "conv_abc")

    assert result.socket is None
    assert result.target is None


@pytest.mark.asyncio
async def test_direct_tmux_attach_records_start_and_exit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Direct tmux attachment records the foreground handoff lifecycle."""
    from omnigent.terminals import ws_common

    startup_events: list[tuple[str, int | None]] = []

    class Process:
        returncode = 0

        async def wait(self) -> int:
            return self.returncode

        def kill(self) -> None:
            self.returncode = -9

    async def spawn(*args: object, **kwargs: object) -> Process:
        del args, kwargs
        return Process()

    async def pane_dead(socket_path: str, tmux_target: str) -> bool:
        assert socket_path == str(tmp_path / "tmux.sock")
        assert tmux_target == "claude:main"
        return True

    def capture_startup_event(
        event: str,
        *,
        session_id: str | None = None,
        exit_code: int | None = None,
    ) -> None:
        del session_id
        startup_events.append((event, exit_code))

    monkeypatch.setattr(claude_native.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(ws_common, "_check_pane_dead_definitive", pane_dead)
    monkeypatch.setattr(claude_native, "record_startup_event", capture_startup_event)

    outcome = await claude_native._attach_direct_tmux(
        tmp_path / "tmux.sock",
        "claude:main",
    )

    assert outcome is claude_native._AttachOutcome.EXITED
    assert startup_events == [
        ("terminal_attach_started", None),
        ("terminal_attach_exited", 0),
    ]


def test_can_attach_direct_tmux_true_when_socket_local_and_tmux_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Direct attach is chosen when the socket exists here and tmux is
    on PATH.

    This is the same-machine fast path: the runner shares this host (its
    tmux socket is on the local filesystem) so the local TTY can attach
    straight to the pane. A ``False`` here would send the user back to
    the WebSocket relay even on their own machine — the exact regression
    this feature fixes.
    """
    socket = tmp_path / "tmux.sock"
    socket.write_text("")
    _make_fake_tmux(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    prepared = claude_native.PreparedClaudeTerminal(
        session_id="conv_abc",
        terminal_id="terminal_claude_main",
        bridge_dir=tmp_path,
        reattached=False,
        tmux_socket=socket,
        tmux_target="main",
    )
    assert claude_native._can_attach_direct_tmux(prepared) is True


def test_can_attach_direct_tmux_false_when_socket_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A non-existent socket means the runner is remote → WebSocket path.

    The socket lives on the runner's filesystem; if it isn't present
    locally the runner is on another machine and a direct attach is
    impossible.
    """
    _make_fake_tmux(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    prepared = claude_native.PreparedClaudeTerminal(
        session_id="conv_abc",
        terminal_id="terminal_claude_main",
        bridge_dir=tmp_path,
        reattached=False,
        tmux_socket=tmp_path / "does-not-exist.sock",
        tmux_target="main",
    )
    assert claude_native._can_attach_direct_tmux(prepared) is False


def test_can_attach_direct_tmux_false_when_tmux_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Without ``tmux`` on PATH the direct attach can't run → WebSocket path.

    PATH is pointed at an empty dir (no tmux stub), so
    ``shutil.which("tmux")`` returns ``None`` even though the socket
    exists.
    """
    socket = tmp_path / "tmux.sock"
    socket.write_text("")
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    monkeypatch.setenv("PATH", str(empty_dir))
    prepared = claude_native.PreparedClaudeTerminal(
        session_id="conv_abc",
        terminal_id="terminal_claude_main",
        bridge_dir=tmp_path,
        reattached=False,
        tmux_socket=socket,
        tmux_target="main",
    )
    assert claude_native._can_attach_direct_tmux(prepared) is False


def test_can_attach_direct_tmux_false_when_fields_none(tmp_path: Path) -> None:
    """
    A terminal that advertised no tmux coordinates → WebSocket path.

    The fresh-launch / reattach paths leave ``tmux_socket`` /
    ``tmux_target`` ``None`` when the runner exposed nothing; the guard
    must reject that rather than calling ``.exists()`` on ``None``.
    """
    prepared = claude_native.PreparedClaudeTerminal(
        session_id="conv_abc",
        terminal_id="terminal_claude_main",
        bridge_dir=tmp_path,
        reattached=False,
    )
    assert claude_native._can_attach_direct_tmux(prepared) is False


@pytest.mark.asyncio
async def test_ensure_local_claude_resume_transcript_uses_workspace_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The resume transcript lands under the *workspace* project dir, not
    the process cwd.

    This is what lets a runner-side cold resume work: the runner passes
    its ``OMNIGENT_RUNNER_WORKSPACE`` (not the runner process's actual
    cwd), so the synthesized transcript sits where the ``claude``
    process — launched with that workspace as cwd — will look for it. If
    the helper ignored ``workspace`` and used ``Path.cwd()``, the file
    would land in the wrong project dir and ``--resume`` would find
    nothing.
    """
    projects = tmp_path / "projects"
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)
    workspace = Path("/work/some-repo")

    def handler(request: httpx.Request) -> httpx.Response:
        """Return a one-message (resumable) item-history page."""
        del request
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "hello"}],
                    }
                ],
                "has_more": False,
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        written = await claude_native._ensure_local_claude_resume_transcript(
            client,
            session_id="conv_abc",
            external_session_id="sid123",
            workspace=workspace,
        )

    expected_dir = projects / claude_native._sanitize_claude_project_name(str(workspace))
    # Under the WORKSPACE-derived project dir (proves the param is
    # honoured, not Path.cwd()), and the file was actually created.
    assert written == expected_dir / "sid123.jsonl"
    assert written.is_file()
    # The synthesized transcript holds the converted message, not an empty
    # file (an empty file would make ``claude --resume`` exit on launch).
    assert written.read_text(encoding="utf-8").strip() != ""


@pytest.mark.asyncio
async def test_ensure_local_claude_resume_transcript_returns_none_when_no_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Empty Omnigent history → ``None`` and no transcript file written.

    ``claude --resume`` against a zero-record transcript exits with "No
    conversation found with session ID" instead of starting; for claude-
    native (terminal == agent) that tears the tmux session down and the
    web UI shows "Bridge closed: terminal resource not found". When the AP
    conversation yields no resumable records the helper must return
    ``None`` (so the caller launches fresh, no ``--resume``) and must NOT
    leave an empty ``<sid>.jsonl`` behind for a later launch to trip over.
    """
    projects = tmp_path / "projects"
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)
    workspace = Path("/work/some-repo")

    def handler(request: httpx.Request) -> httpx.Response:
        """Return an empty (but valid) item-history page."""
        del request
        return httpx.Response(200, json={"data": [], "has_more": False})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        written = await claude_native._ensure_local_claude_resume_transcript(
            client,
            session_id="conv_abc",
            external_session_id="sid123",
            workspace=workspace,
        )

    assert written is None
    expected = (
        projects / claude_native._sanitize_claude_project_name(str(workspace)) / "sid123.jsonl"
    )
    assert not expected.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [499, 500])
async def test_fetch_resume_items_retries_smaller_pages_on_unavailable_history(
    status_code: int,
) -> None:
    """
    A cancelled upstream call or 5xx retries the page at a smaller size.

    A deployed backend can fail reading one oversized page of a big
    conversation while serving the same rows fine at smaller page sizes.
    The history is recoverable, so the fetch must shrink the page and keep
    going instead of raising (which would silently cold-start a blank
    Claude session).
    """
    requested_limits: list[int] = []
    total = 600

    def handler(request: httpx.Request) -> httpx.Response:
        limit = int(request.url.params["limit"])
        requested_limits.append(limit)
        if limit > 400:
            return httpx.Response(status_code, json={"error": {"code": "unavailable"}})
        after = request.url.params.get("after")
        start = int(after) + 1 if after is not None else 0
        page = [
            {"type": "message", "id": str(i), "role": "user", "content": []}
            for i in range(start, min(start + limit, total))
        ]
        last = page[-1]["id"] if page else None
        return httpx.Response(
            200,
            json={"data": page, "has_more": start + limit < total, "last_id": last},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        items = await claude_native._fetch_all_session_items_for_claude_resume(client, "conv_abc")

    # Every item arrives exactly once, in order — the degrade must not
    # drop or duplicate rows across the retried page boundary.
    assert [item["id"] for item in items] == [str(i) for i in range(total)]
    # The first request went out at the full page size, 500'd, and the
    # fetch degraded (halving through the still-failing 500) until pages
    # served, instead of raising.
    assert requested_limits[0] == 1000
    assert requested_limits == sorted(requested_limits, reverse=True)
    assert requested_limits[-1] <= 400


@pytest.mark.asyncio
async def test_fetch_resume_items_retries_smaller_pages_on_dropped_connection() -> None:
    """
    A connection dropped mid-response on a large page degrades like a 5xx.

    A backend choking on an oversized page may sever the connection instead
    of returning a clean 500; the fetch must retry the page smaller rather
    than abandoning the resume.
    """
    requested_limits: list[int] = []
    total = 300

    def handler(request: httpx.Request) -> httpx.Response:
        limit = int(request.url.params["limit"])
        requested_limits.append(limit)
        if limit > 400:
            raise httpx.ReadError("connection dropped", request=request)
        after = request.url.params.get("after")
        start = int(after) + 1 if after is not None else 0
        page = [
            {"type": "message", "id": str(i), "role": "user", "content": []}
            for i in range(start, min(start + limit, total))
        ]
        last = page[-1]["id"] if page else None
        return httpx.Response(
            200,
            json={"data": page, "has_more": start + limit < total, "last_id": last},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        items = await claude_native._fetch_all_session_items_for_claude_resume(client, "conv_abc")

    assert [item["id"] for item in items] == [str(i) for i in range(total)]
    assert requested_limits[0] == 1000
    assert requested_limits[-1] <= 400


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [429, 499])
async def test_fetch_resume_items_retries_only_the_failed_page(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    """
    A throttled or cancelled read retains its cursor until the page succeeds.

    After a mass runner reconnect the server throttles the history reads of
    every re-initializing session. Treating that as a contract error dropped
    the resume and relaunched Claude without its conversation.
    """
    requested: list[tuple[str | None, int]] = []
    sleeps: list[float] = []
    total = 30

    def handler(request: httpx.Request) -> httpx.Response:
        limit = int(request.url.params["limit"])
        after = request.url.params.get("after")
        requested.append((after, limit))
        if after == "9" and sum(cursor == "9" for cursor, _ in requested) == 1:
            return httpx.Response(
                status_code,
                headers={"Retry-After": "2"},
                json={"error_code": "RESOURCE_EXHAUSTED"},
            )
        start = int(after) + 1 if after is not None else 0
        page = [
            {"type": "message", "id": str(i), "role": "user", "content": []}
            for i in range(start, min(start + 10, total))
        ]
        return httpx.Response(
            200,
            json={"data": page, "has_more": start + 10 < total, "last_id": page[-1]["id"]},
        )

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(native_terminal, "_sleep", fake_sleep)
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        items = await claude_native._fetch_all_session_items_for_claude_resume(client, "conv_abc")

    assert [item["id"] for item in items] == [str(i) for i in range(total)]
    limit = claude_native._CLAUDE_RESUME_ITEMS_PAGE_LIMIT
    recovered_limit = limit if status_code == 429 else limit // 2
    assert requested == [
        (None, limit),
        ("9", limit),
        ("9", recovered_limit),
        ("19", recovered_limit),
    ]
    assert sleeps == ([2.0] if status_code == 429 else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 409, 422])
async def test_fetch_resume_items_raises_on_permanent_rejection_without_retry(
    status_code: int,
) -> None:
    """A permanent rejection raises immediately, without a page-size retry."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        del request
        calls += 1
        return httpx.Response(status_code, json={"error": {"code": "rejected"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        with pytest.raises(click.ClickException):
            await claude_native._fetch_all_session_items_for_claude_resume(client, "conv_abc")

    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [499, 500])
async def test_fetch_resume_items_raises_when_unavailable_at_floor(status_code: int) -> None:
    """Unavailable history at the smallest page size still raises."""
    requested_limits: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_limits.append(int(request.url.params["limit"]))
        return httpx.Response(status_code, json={"error": {"code": "unavailable"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        with pytest.raises(claude_native._ResumeHistoryUnavailableError, match=str(status_code)):
            await claude_native._fetch_all_session_items_for_claude_resume(client, "conv_abc")

    # Degraded down to the floor, then gave up — bounded, no infinite loop.
    assert requested_limits[-1] == claude_native._CLAUDE_RESUME_ITEMS_PAGE_LIMIT_FLOOR
    assert requested_limits == sorted(requested_limits, reverse=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [500, 429, 499])
@pytest.mark.parametrize("resume_copy", [False, True])
async def test_resume_transcript_falls_back_to_local_file_when_history_unfetchable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    resume_copy: bool,
) -> None:
    """
    Server history unreachable + intact local transcript → resume from it.

    When every page size fails, or throttling outlasts the 429 retries, a
    previous run's local ``~/.claude/projects/<ws>/<sid>.jsonl`` still holds
    the conversation; resuming from it beats silently launching a blank
    session. A transcript root left by an earlier sandboxed launch doesn't
    confine this unsandboxed one.
    """
    from omnigent.harnesses.claude_native import bridge as claude_native_bridge

    projects = tmp_path / "projects"
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    workspace = Path("/work/some-repo")
    target_dir = projects / claude_native._sanitize_claude_project_name(str(workspace))
    target_dir.mkdir(parents=True)
    local = target_dir / "sid123.jsonl"
    local.write_text('{"type":"user"}\n', encoding="utf-8")
    bridge_dir = claude_native_bridge.bridge_dir_for_conversation_id("conv_abc")
    stale_root = tmp_path / "earlier-sandbox" / "projects" / "-launch"
    stale_root.mkdir(parents=True)
    claude_native_bridge.set_sandboxed_transcript_root(bridge_dir, stale_root)

    async def no_sleep(delay: float) -> None:
        del delay

    monkeypatch.setattr(native_terminal, "_sleep", no_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(status_code, json={"error": {"code": "unavailable"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        written = await claude_native._ensure_local_claude_resume_transcript(
            client,
            session_id="conv_abc",
            external_session_id="sid123",
            workspace=workspace,
            bridge_dir=bridge_dir,
            resume_copy=resume_copy,
        )

    assert written == local
    assert local.with_suffix(".omnigent-resume-copy").exists() == resume_copy
    # The untouched local transcript is used as-is, never overwritten with
    # partial server state.
    assert local.read_text(encoding="utf-8") == '{"type":"user"}\n'


@pytest.mark.asyncio
async def test_resume_transcript_ignores_corrupt_local_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A non-JSONL local file is not a resumable fallback.

    ``claude --resume`` against a corrupt transcript exits fatally instead
    of starting, so the fallback must reject it and surface the fetch
    failure.
    """
    projects = tmp_path / "projects"
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)
    workspace = Path("/work/some-repo")
    target_dir = projects / claude_native._sanitize_claude_project_name(str(workspace))
    target_dir.mkdir(parents=True)
    (target_dir / "sid123.jsonl").write_text("not json at all\n", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(500, json={"error": {"code": "internal_error"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        with pytest.raises(click.ClickException):
            await claude_native._ensure_local_claude_resume_transcript(
                client,
                session_id="conv_abc",
                external_session_id="sid123",
                workspace=workspace,
            )


@pytest.mark.asyncio
async def test_resume_transcript_ignores_binary_local_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A binary (non-UTF-8) local file is not a resumable fallback.

    Decoding fails mid-iteration rather than at ``json.loads``, so the
    validator must degrade to "not resumable" instead of propagating a
    ``UnicodeDecodeError`` out of the fallback path.
    """
    projects = tmp_path / "projects"
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)
    workspace = Path("/work/some-repo")
    target_dir = projects / claude_native._sanitize_claude_project_name(str(workspace))
    target_dir.mkdir(parents=True)
    (target_dir / "sid123.jsonl").write_bytes(b"\xff\xfe\x00\x01 not utf-8 \x80\n")

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(500, json={"error": {"code": "internal_error"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        with pytest.raises(click.ClickException):
            await claude_native._ensure_local_claude_resume_transcript(
                client,
                session_id="conv_abc",
                external_session_id="sid123",
                workspace=workspace,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403, 404])
async def test_resume_transcript_ignores_local_file_on_4xx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    """
    A 4xx contract error never falls back to a local transcript.

    A 404/401/403 means the server explicitly rejected the conversation;
    reviving local history could resume the wrong (e.g. deleted or
    reassigned) session, so the failure must surface even when an intact
    local transcript exists.
    """
    projects = tmp_path / "projects"
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)
    workspace = Path("/work/some-repo")
    target_dir = projects / claude_native._sanitize_claude_project_name(str(workspace))
    target_dir.mkdir(parents=True)
    (target_dir / "sid123.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(status_code, json={"error": {"code": "rejected"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        with pytest.raises(click.ClickException):
            await claude_native._ensure_local_claude_resume_transcript(
                client,
                session_id="conv_abc",
                external_session_id="sid123",
                workspace=workspace,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [499, 500])
async def test_resume_transcript_raises_when_history_unfetchable_and_no_local_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    """No server history and no local transcript → the failure surfaces."""
    projects = tmp_path / "projects"
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(status_code, json={"error": {"code": "unavailable"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        with pytest.raises(claude_native._ResumeHistoryUnavailableError, match=str(status_code)):
            await claude_native._ensure_local_claude_resume_transcript(
                client,
                session_id="conv_abc",
                external_session_id="sid123",
                workspace=Path("/work/some-repo"),
            )


def _resume_rebuild_handler(
    *,
    fail_file_fetch: bool = False,
    malformed_meta: bool = False,
) -> Any:
    """Mock server for resume-rebuild tests: history with a file_id image."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/resources/files/file_img/content"):
            if fail_file_fetch:
                return httpx.Response(404)
            return httpx.Response(200, content=b"png-bytes", headers={"content-type": "image/png"})
        if path.endswith("/resources/files/file_img"):
            if fail_file_fetch:
                return httpx.Response(404)
            if malformed_meta:
                # A proxy/gateway answering 200 with an HTML error page.
                return httpx.Response(
                    200,
                    content=b"<html>gateway error</html>",
                    headers={"content-type": "text/html"},
                )
            return httpx.Response(
                200,
                json={"id": "file_img", "filename": "photo.png", "content_type": "image/png"},
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {
                                "type": "input_image",
                                "file_id": "file_img",
                                "filename": "photo.png",
                            },
                            {"type": "input_text", "text": "look at this image"},
                        ],
                    }
                ],
                "has_more": False,
            },
        )

    return handler


@pytest.mark.asyncio
async def test_ensure_local_claude_resume_transcript_rematerializes_image_blocks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A prior-turn image survives the resume-transcript rebuild.

    Items are persisted with unresolved ``file_id`` blocks and the old
    converter kept only ``input_text`` blocks, so every relaunch silently
    dropped the image from Claude's rebuilt transcript — the only
    survivor was a machine-local tmp path that is dead after a
    cross-machine resume or tmp cleanup. The rebuild must fetch the bytes
    back, re-materialize them under the session bridge dir, and reference
    the fresh file with a live ``[Attached: <path>]`` line.
    """
    from omnigent.harnesses.claude_native import bridge as claude_native_bridge

    projects = tmp_path / "projects"
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)
    bridge_dir = tmp_path / "bridge"
    monkeypatch.setattr(
        claude_native_bridge, "bridge_dir_for_conversation_id", lambda _conv: bridge_dir
    )
    workspace = Path("/work/some-repo")

    transport = httpx.MockTransport(_resume_rebuild_handler())
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        written = await claude_native._ensure_local_claude_resume_transcript(
            client,
            session_id="conv_abc",
            external_session_id="sid123",
            workspace=workspace,
        )

    assert written is not None
    records = [json.loads(line) for line in written.read_text(encoding="utf-8").splitlines()]
    user_content = records[0]["message"]["content"]
    # A lone surviving block collapses to a plain string.
    texts = (
        [user_content]
        if isinstance(user_content, str)
        else [block["text"] for block in user_content]
    )
    attached_lines = [t for t in texts if t.startswith("[Attached: ")]
    assert attached_lines, f"image block was silently dropped from the rebuild: {texts}"
    attached_path = Path(attached_lines[0].removeprefix("[Attached: ").removesuffix("]"))
    # The referenced file is live on THIS machine with the fetched bytes.
    assert attached_path.parent == attachment_cache_dir(bridge_dir)
    assert attached_path.read_bytes() == b"png-bytes"
    assert "look at this image" in " ".join(texts)
    assert "file_id" not in written.read_text(encoding="utf-8")


def test_resume_rebuild_delivers_a_zip_to_the_attachment_cache(tmp_path: Path) -> None:
    """A resumed ZIP is cached without requiring workspace configuration."""
    from omnigent.harnesses.claude_native.bridge import _CONFIG_FILE

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    workspace = tmp_path / "repo"
    workspace.mkdir()
    # No bridge config yet, and a stale one would name the previous workspace.
    assert not (bridge_dir / _CONFIG_FILE).exists()
    zip_bytes = b"PK\x03\x04 resumed zip"
    content = [
        {
            "type": "input_file",
            "filename": "bundle.zip",
            "file_data": "data:application/zip;base64," + base64.b64encode(zip_bytes).decode(),
        }
    ]

    blocks = claude_native._claude_attachment_text_blocks_from_api_content(content, bridge_dir)

    expected = attachment_cache_dir(bridge_dir) / "bundle.zip"
    assert blocks == [{"type": "text", "text": f"[Attached: {expected}]"}]
    assert expected.read_bytes() == zip_bytes
    assert list(workspace.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("resume_path", ["legacy", "runner", "cli"])
async def test_resume_restores_attachments_using_the_launch_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resume_path: str,
) -> None:
    """A cold transcript rebuild downloads ZIP files into the attachment cache."""
    from omnigent.harnesses.claude_native import bridge as claude_native_bridge
    from omnigent.harnesses.claude_native.bridge import _CONFIG_FILE

    projects = tmp_path / "projects"
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)
    legacy_bridge = tmp_path / "legacy-bridge"
    bridge_dir = legacy_bridge if resume_path == "legacy" else tmp_path / "live-bridge"
    monkeypatch.setattr(
        claude_native_bridge, "bridge_dir_for_conversation_id", lambda _conv: legacy_bridge
    )

    def live_bridge(bridge_id: str) -> Path:
        assert bridge_id == "rotated-bridge-id"
        return bridge_dir

    monkeypatch.setattr(claude_native, "bridge_dir_for_bridge_id", live_bridge)
    workspace = tmp_path / "replacement-repo"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    zip_bytes = b"PK\x03\x04 resumed zip"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/sessions/conv_abc":
            return httpx.Response(
                200,
                json={
                    "external_session_id": "sid123",
                    "labels": {
                        "omnigent.wrapper": "claude-code-native-ui",
                        claude_native.BRIDGE_ID_LABEL_KEY: "rotated-bridge-id",
                    },
                },
            )
        if path.endswith("/resources/files/file_zip/content"):
            return httpx.Response(200, content=zip_bytes)
        if path.endswith("/resources/files/file_zip"):
            return httpx.Response(
                200,
                json={
                    "id": "file_zip",
                    "name": "bundle.zip",
                    "content_type": "application/zip",
                },
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {
                                "type": "input_file",
                                "file_id": "file_zip",
                                "filename": "bundle.zip",
                            },
                            {"type": "input_text", "text": "unpack this"},
                        ],
                    }
                ],
                "has_more": False,
            },
        )

    transport = httpx.MockTransport(handler)
    expected = attachment_cache_dir(bridge_dir) / "bundle.zip"
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        for attempt in range(2):
            if resume_path == "cli":
                args = await claude_native._resolve_cold_resume_args(client, "conv_abc")
                assert args == ("--resume", "sid123")
                written = claude_native._claude_project_dir_for_cwd(workspace) / "sid123.jsonl"
            else:
                written = await claude_native._ensure_local_claude_resume_transcript(
                    client,
                    session_id="conv_abc",
                    external_session_id="sid123",
                    workspace=workspace,
                    bridge_dir=bridge_dir if resume_path == "runner" else None,
                )
            assert expected.read_bytes() == zip_bytes
            assert list(workspace.iterdir()) == []
            if attempt == 0:
                expected.unlink()

    assert not (bridge_dir / _CONFIG_FILE).exists()
    expected = attachment_cache_dir(bridge_dir) / "bundle.zip"
    assert expected.read_bytes() == zip_bytes
    assert written is not None
    assert f"[Attached: {expected}]" in written.read_text(encoding="utf-8")

    if resume_path != "legacy":
        assert not attachment_cache_dir(legacy_bridge).exists()


def test_resume_rebuild_ignores_a_stale_bridge_workspace(tmp_path: Path) -> None:
    """A config left by the previous launch must not redirect the rebuild."""
    from omnigent.harnesses.claude_native.bridge import _CONFIG_FILE

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    stale = tmp_path / "old-repo"
    stale.mkdir()
    (bridge_dir / _CONFIG_FILE).write_text(json.dumps({"workspace": str(stale)}))
    replacement = tmp_path / "new-repo"
    replacement.mkdir()
    content = [
        {
            "type": "input_file",
            "filename": "bundle.zip",
            "file_data": "data:application/zip;base64," + base64.b64encode(b"PK zip").decode(),
        }
    ]

    blocks = claude_native._claude_attachment_text_blocks_from_api_content(content, bridge_dir)

    expected = attachment_cache_dir(bridge_dir) / "bundle.zip"
    assert blocks == [{"type": "text", "text": f"[Attached: {expected}]"}]
    assert list(stale.iterdir()) == []
    assert list(replacement.iterdir()) == []


@pytest.mark.asyncio
async def test_ensure_local_claude_resume_transcript_marks_unresolvable_attachment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A fetch-back failure leaves a visible marker, never a silent drop.

    When the file resource endpoints fail (auth/proxy/deleted file), the
    rebuilt record must carry the could-not-load placeholder so the model
    and the user see the attachment was lost instead of hallucinating.
    """
    from omnigent.harnesses.claude_native import bridge as claude_native_bridge

    projects = tmp_path / "projects"
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)
    bridge_dir = tmp_path / "bridge"
    monkeypatch.setattr(
        claude_native_bridge, "bridge_dir_for_conversation_id", lambda _conv: bridge_dir
    )
    workspace = Path("/work/some-repo")

    transport = httpx.MockTransport(_resume_rebuild_handler(fail_file_fetch=True))
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        written = await claude_native._ensure_local_claude_resume_transcript(
            client,
            session_id="conv_abc",
            external_session_id="sid123",
            workspace=workspace,
        )

    assert written is not None
    records = [json.loads(line) for line in written.read_text(encoding="utf-8").splitlines()]
    user_content = records[0]["message"]["content"]
    texts = (
        [user_content]
        if isinstance(user_content, str)
        else [block["text"] for block in user_content]
    )
    assert "[Attachment photo.png could not be loaded]" in texts
    assert "look at this image" in " ".join(texts)


@pytest.mark.asyncio
async def test_ensure_local_claude_resume_transcript_survives_malformed_file_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A 200-but-unparseable metadata response must not abort the rebuild.

    Metadata only supplies the media-type hint; when its body is garbage
    (a proxy answering 200 with an HTML error page), the resolver falls
    back to the content response's ``Content-Type`` and the attachment
    still re-materializes — the whole transcript rebuild must not die on
    one bad metadata body.
    """
    from omnigent.harnesses.claude_native import bridge as claude_native_bridge

    projects = tmp_path / "projects"
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)
    bridge_dir = tmp_path / "bridge"
    monkeypatch.setattr(
        claude_native_bridge, "bridge_dir_for_conversation_id", lambda _conv: bridge_dir
    )
    workspace = Path("/work/some-repo")

    transport = httpx.MockTransport(_resume_rebuild_handler(malformed_meta=True))
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        written = await claude_native._ensure_local_claude_resume_transcript(
            client,
            session_id="conv_abc",
            external_session_id="sid123",
            workspace=workspace,
        )

    assert written is not None
    records = [json.loads(line) for line in written.read_text(encoding="utf-8").splitlines()]
    user_content = records[0]["message"]["content"]
    texts = (
        [user_content]
        if isinstance(user_content, str)
        else [block["text"] for block in user_content]
    )
    attached_lines = [t for t in texts if t.startswith("[Attached: ")]
    assert attached_lines, f"attachment was dropped on malformed metadata: {texts}"
    attached_path = Path(attached_lines[0].removeprefix("[Attached: ").removesuffix("]"))
    # Bytes came from the content response; the media type came from its
    # Content-Type header, not the unparseable metadata body.
    assert attached_path.read_bytes() == b"png-bytes"
    assert "look at this image" in " ".join(texts)


@pytest.mark.asyncio
async def test_create_claude_session_omits_title_for_generic_seed_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Session creation must not seed a title in create-time metadata.

    The previous placeholder-title carve-out has been removed: claude-
    native sessions now go through the same generic title-seed path as
    every other session — created with no title, then populated by
    ``_seed_missing_title_from_user_message`` on the first forwarded
    user message. The sidebar fills the create-to-first-message gap
    by rendering a default label off the
    ``omnigent.wrapper = claude-code-native-ui`` label
    (see ``web/src/shell/sidebarNav.ts::conversationDisplayLabel``).
    The labels must still reach the server unchanged because that
    sidebar fallback keys off the wrapper label.
    """
    captured_metadata: dict[str, object] = {}
    startup_events: list[tuple[str, str | None]] = []
    session_id_returned = "conv_0123456789abcdef"

    def capture_startup_event(
        event: str,
        *,
        session_id: str | None = None,
        exit_code: int | None = None,
    ) -> None:
        del exit_code
        startup_events.append((event, session_id))

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Mock POST /v1/sessions (create). PATCH must not be issued.

        :param request: Incoming mock HTTP request.
        :returns: Mock Omnigent response.
        """
        if request.method == "POST":
            body = request.content.decode("utf-8")
            marker = 'name="metadata"'
            idx = body.find(marker)
            assert idx != -1, f"metadata part not found in body: {body!r}"
            json_start = body.index("\r\n\r\n", idx) + 4
            json_end = body.index("\r\n", json_start)
            captured_metadata.update(json.loads(body[json_start:json_end]))
            return httpx.Response(200, json={"session_id": session_id_returned})
        raise AssertionError(
            f"unexpected request: {request.method} {request.url}; "
            "_create_claude_session must not PATCH the title — the server's "
            "seed helper now populates an empty title on the first user message."
        )

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(claude_native, "record_startup_event", capture_startup_event)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        session_id = await claude_native._create_claude_session(
            client,
            b"fake-bundle-bytes",
            bridge_id="bridge_abc",
        )

    assert session_id == session_id_returned
    assert startup_events == [("session_resolved", session_id_returned)]
    # No title in metadata: any title here would defeat the generic seed
    # path and resurrect the claude-specific carve-out we just removed.
    assert "title" not in captured_metadata, (
        f"_create_claude_session must not include a title; the placeholder "
        f"behavior was removed in favor of the generic seed path plus a "
        f"label-driven sidebar default. Got title="
        f"{captured_metadata.get('title')!r}."
    )
    # Labels still reach the server unchanged: the sidebar's "Claude Code"
    # default label depends on the wrapper label being present.
    assert captured_metadata["labels"] == {
        **claude_native._SESSION_LABELS,
        claude_native.BRIDGE_ID_LABEL_KEY: "bridge_abc",
    }, (
        "_SESSION_LABELS must reach the server unchanged — the sidebar "
        "uses the wrapper label to render 'Claude Code' as the default "
        "display name until the seed helper populates an actual title."
    )


# ---------------------------------------------------------------------------
# Reconnect tests
#
# These tests cover the reconnect loop that lets ``omnigent claude``
# survive a remote-server bounce. The bug they guard against:
# previously, a single transient WebSocket close took down the entire
# TUI session — the user had to relaunch and lost their live Claude
# state. After the fix, the wrapper retries the WS attach with capped
# exponential backoff and invokes a recovery callback so the runner
# subprocess and session→runner binding are restored before each
# reconnect attempt.
# ---------------------------------------------------------------------------


@dataclass
class _AttachCallRecord:
    """
    One :func:`_attach_with_reconnect` attach attempt captured by a fake.

    :param attach_url: URL the helper passed in. Stable across attempts
        because the reconnect loop reuses the URL it was constructed with.
    :param headers: Auth headers the helper passed in. Same stability
        guarantee as ``attach_url`` — headers are not re-resolved per
        attempt by the reconnect loop itself (the optional ``recover``
        callback owns header refresh).
    """

    attach_url: str
    headers: dict[str, str]


@dataclass
class _ScriptedAttach:
    """
    Scripted attach callable for reconnect-loop tests.

    Each entry in *script* is either ``True`` (treat as user-requested
    exit), ``False`` (treat as server-initiated close), or a
    ``BaseException`` instance to raise.

    :param script: List of outcomes the fake will produce one per
        invocation, in order. Test must size the script so it lasts as
        many attempts as the loop will make — extra entries are ignored,
        a too-short script raises ``IndexError`` to fail loudly.
    :param calls: Captured record of each invocation, in order. Tests
        assert on this to verify the loop's retry shape.
    """

    script: list[bool | BaseException]
    calls: list[_AttachCallRecord] = field(default_factory=list)

    async def __call__(self, attach_url: str, *, headers: dict[str, str]) -> bool:
        """
        Invoke the next scripted outcome.

        :param attach_url: URL passed by :func:`_attach_with_reconnect`.
        :param headers: Headers passed by :func:`_attach_with_reconnect`.
        :returns: ``True`` or ``False`` per the script; raises if the
            script entry is an exception.
        """
        self.calls.append(_AttachCallRecord(attach_url=attach_url, headers=dict(headers)))
        outcome = self.script[len(self.calls) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _make_connection_closed(code: int) -> ConnectionClosedError:
    """
    Build a :class:`ConnectionClosedError` whose ``rcvd`` reports *code*.

    :param code: The WebSocket close code the peer would have sent,
        e.g. ``WS_CLOSE_TERMINAL_NOT_FOUND`` (``4404``).
    :returns: A real ``ConnectionClosedError``. The reconnect helper
        introspects ``rcvd.code`` to decide whether to retry, so the
        ``rcvd`` close frame must be populated.
    """
    # ConnectionClosedError's signature: (rcvd, sent). We populate
    # `rcvd` so _is_terminal_not_found_close can read .rcvd.code.
    return ConnectionClosedError(Close(code, ""), None)


@pytest.mark.asyncio
async def test_attach_with_reconnect_exits_immediately_on_user_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A user-initiated exit (``attach`` returns ``True``) ends the loop
    on the first attempt.

    Without this behavior the wrapper would keep retrying the WebSocket
    handshake after the user pressed Ctrl+D, ignoring their request to
    leave the session.
    """
    # Patch sleep so the test never waits in the backoff branch (if the
    # loop were buggy, a wrong branch would hit asyncio.sleep with the
    # initial 0.5s delay — 100ms × n is fast but visible).
    monkeypatch.setattr(claude_native, "_sleep", _noop_sleep)
    attach = _ScriptedAttach(script=[True])

    await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers={"Authorization": "Bearer tok"},
        recover=_noop_async,
    )

    # Exactly one attach call — no retries after a clean user exit.
    # If two calls land here, the loop is treating "user exit" as
    # "server bounce" and the user can't actually leave the session.
    assert len(attach.calls) == 1, (
        f"expected 1 attach call on user exit, got {len(attach.calls)}; "
        "the loop is retrying after a user-initiated EOF"
    )


@pytest.mark.asyncio
async def test_attach_with_reconnect_passes_terminal_gone_probe_to_attach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Reconnect wiring enables the client-side terminal-gone watcher.

    The production ``omnigent claude`` path passes
    :func:`attach_local_terminal` through ``_attach_with_reconnect``.
    This test pins the handoff: when client-side close-on-gone is
    enabled, the attach callable receives a probe that checks the
    current terminal resource with the short watcher timeout.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    probe_calls: list[tuple[str, str, float]] = []
    attach_probe_seen = False

    async def fake_is_terminal_resource_gone(
        *,
        base_url: str,
        headers: dict[str, str],
        session_id: str,
        terminal_id: str,
        timeout_s: float = 10.0,
    ) -> bool:
        """
        Capture probe arguments and report the terminal gone.

        :param base_url: Omnigent base URL.
        :param headers: HTTP headers.
        :param session_id: Session id.
        :param terminal_id: Terminal resource id.
        :param timeout_s: Probe timeout in seconds.
        :returns: ``True``.
        """
        del base_url, headers
        probe_calls.append((session_id, terminal_id, timeout_s))
        return True

    async def fake_attach(
        attach_url: str,
        *,
        headers: dict[str, str],
        terminal_gone_probe: Any = None,
    ) -> bool:
        """
        Assert the terminal-gone probe is passed into attach.

        :param attach_url: Attach WebSocket URL.
        :param headers: WebSocket handshake headers.
        :param terminal_gone_probe: Probe passed by the reconnect loop.
        :returns: ``True`` to end the reconnect loop.
        """
        nonlocal attach_probe_seen
        assert attach_url.endswith(
            "/v1/sessions/conv_abc/resources/terminals/terminal_claude_main/attach"
        )
        assert headers == {"Authorization": "Bearer tok"}
        assert terminal_gone_probe is not None
        attach_probe_seen = await terminal_gone_probe()
        return True

    monkeypatch.setattr(
        claude_native,
        "_is_terminal_resource_gone",
        fake_is_terminal_resource_gone,
    )

    await claude_native._attach_with_reconnect(
        attach=fake_attach,
        attach_url="wss://example.com/original",
        headers={"Authorization": "Bearer tok"},
        recover=None,
        base_url="https://example.com",
        session_id="conv_abc",
        terminal_id="terminal_claude_main",
        close_attach_on_terminal_gone=True,
    )

    assert attach_probe_seen is True
    assert probe_calls == [
        (
            "conv_abc",
            "terminal_claude_main",
            claude_native._CLAUDE_TERMINAL_GONE_WATCH_HTTP_TIMEOUT_S,
        )
    ]


@pytest.mark.asyncio
async def test_attach_with_reconnect_retries_after_websocket_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A non-terminal WebSocket exception triggers a backoff retry.

    Without retry, a server bounce that surfaces as an abnormal close
    would end the TUI session (the original reconnect bug).
    """
    monkeypatch.setattr(claude_native, "_sleep", _noop_sleep)
    # First two attempts raise a non-terminal abnormal-close error
    # (1011 is a server-side internal error — exactly the kind of
    # close a uvicorn restart can produce). Third attempt succeeds
    # with a user exit so the loop terminates.
    attach = _ScriptedAttach(
        script=[
            _make_connection_closed(1011),
            _make_connection_closed(1006),
            True,
        ],
    )

    await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers={"Authorization": "Bearer tok"},
        recover=lambda: _noop_async(),
    )

    # Three attach calls = two failures + one success. Anything less
    # (e.g. 1) means the loop is propagating the exception instead of
    # retrying — i.e. the reconnect bug is back.
    assert len(attach.calls) == 3, (
        f"expected 3 attach calls (2 fail + 1 succeed), got {len(attach.calls)}; "
        "the reconnect loop is not retrying after a transient WS error"
    )


def _runner_not_connected() -> ConnectionClosedError:
    """The close the terminal-attach route sends while the session's runner is offline."""
    return ConnectionClosedError(Close(1013, "session runner is not connected"), None)


@pytest.mark.asyncio
async def test_attach_with_reconnect_backs_off_to_a_minute_while_the_runner_is_offline(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Repeated 1013 closes wait longer each time, up to a minute, and are reported once.

    The loop used to redial every 5 s and print a reconnect line each time, for as long as
    a CLI stayed open against an offline runner.
    """
    sleeps: list[float] = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(claude_native, "_sleep", record_sleep)
    attach = _ScriptedAttach(script=[*(_runner_not_connected() for _ in range(9)), True])

    await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers={},
        recover=lambda: _noop_async(),
    )

    steps = [0.5, 1, 2, 4, 8, 16, 32, 60, 60]
    assert len(sleeps) == len(steps), sleeps
    # Jittered over half to all of each step, so waiting CLIs don't redial together.
    jittered = zip(sleeps, steps, strict=True)
    assert all(step / 2 <= slept < step for slept, step in jittered), sleeps
    err = capsys.readouterr().err
    assert err.count("Claude session unavailable (session runner is not connected)") == 1, err
    assert "reconnecting..." not in err


@pytest.mark.asyncio
async def test_attach_with_reconnect_starts_over_after_a_healthy_attach(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Once an attach has stayed up, the next offline runner waits briefly again."""
    now = [0.0]
    sleeps: list[float] = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    async def attach(attach_url: str, *, headers: dict[str, str]) -> bool:
        calls.append(attach_url)
        if len(calls) == 5:
            return True
        if len(calls) == 4:
            now[0] += 600  # the runner came back, and this attach stayed up ten minutes
        raise _runner_not_connected()

    calls: list[str] = []
    monkeypatch.setattr(claude_native, "_sleep", record_sleep)
    monkeypatch.setattr(claude_native, "_attach_clock", lambda: now[0])

    await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers={},
        recover=lambda: _noop_async(),
    )

    assert len(sleeps) == 4, sleeps
    assert 0.25 <= sleeps[0] <= 0.5 and 0.5 <= sleeps[1] <= 1 and 1 <= sleeps[2] <= 2, sleeps
    assert 0.25 <= sleeps[3] <= 0.5, sleeps
    # One notice per offline spell.
    assert capsys.readouterr().err.count("session unavailable") == 2


@pytest.mark.asyncio
async def test_attach_with_reconnect_keeps_the_backoff_after_a_slow_failed_handshake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handshake that times out after 10 s attached nothing, so the backoff isn't reset."""
    now = [0.0]
    sleeps: list[float] = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    async def attach(attach_url: str, *, headers: dict[str, str]) -> bool:
        calls.append(attach_url)
        if len(calls) == 5:
            return True
        if len(calls) == 4:
            now[0] += 10
            raise TimeoutError("timed out during opening handshake")
        raise _runner_not_connected()

    calls: list[str] = []
    monkeypatch.setattr(claude_native, "_sleep", record_sleep)
    monkeypatch.setattr(claude_native, "_attach_clock", lambda: now[0])

    await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers={},
        recover=lambda: _noop_async(),
    )

    # Three refusals left the next step at 4 s; the failed handshake waits that, not 0.5 s.
    assert len(sleeps) == 4, sleeps
    assert sleeps[3] == 4, sleeps


@pytest.mark.asyncio
async def test_attach_with_reconnect_uses_session_name_in_clean_close_message(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Shared reconnect messages identify the active native wrapper."""
    monkeypatch.setattr(claude_native, "_sleep", _noop_sleep)
    attach = _ScriptedAttach(script=[False, True])

    await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers={"Authorization": "Bearer tok"},
        recover=lambda: _noop_async(),
        session_name="Codex",
    )

    captured = capsys.readouterr()
    assert "Codex session connection closed by server; reconnecting..." in captured.err
    assert "Claude session" not in captured.err


@pytest.mark.asyncio
async def test_attach_with_reconnect_exits_silently_on_terminal_not_found_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Close code 4404 (``WS_CLOSE_TERMINAL_NOT_FOUND``) means the terminal
    resource is gone — typically Claude exited and the tmux session
    died — so reconnecting is futile. The helper must return cleanly
    without raising and without further attach attempts.

    A regression here would either spin the loop forever against a
    terminal that no longer exists, or surface the ConnectionClosed up
    the stack as a crash on what is a normal end-of-session.
    """
    monkeypatch.setattr(claude_native, "_sleep", _noop_sleep)
    attach = _ScriptedAttach(script=[_make_connection_closed(WS_CLOSE_TERMINAL_NOT_FOUND)])

    # No exception should escape — terminal-gone is a clean end state.
    await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers={"Authorization": "Bearer tok"},
        recover=lambda: _noop_async(),
    )

    # Single attach — the loop must not retry after 4404 because the
    # server has authoritatively said "no such resource". If 2 land
    # here, the loop is wasting backoff time on a doomed reconnect.
    assert len(attach.calls) == 1, (
        f"expected 1 attach call on terminal-not-found close, got {len(attach.calls)}; "
        "the loop is retrying after the terminal is permanently gone"
    )


@pytest.mark.asyncio
async def test_attach_with_reconnect_reports_detached_on_4405_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Close code 4405 (``WS_CLOSE_TERMINAL_DETACHED``) means the user
    detached from tmux — the session and Claude are still alive. The
    loop must end WITHOUT reconnecting and report ``DETACHED`` so the
    launcher keeps the runner serving the web UI.

    A regression here would either reconnect (snapping the user back
    into the session they tried to leave) or report ``EXITED`` (the old
    bug: the launcher then tears the runner down and the web UI flips
    to "Agent disconnected" even though Claude is still running).
    """

    monkeypatch.setattr(claude_native, "_sleep", _noop_sleep)
    attach = _ScriptedAttach(script=[_make_connection_closed(WS_CLOSE_TERMINAL_DETACHED)])

    outcome = await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers={"Authorization": "Bearer tok"},
        recover=lambda: _noop_async(),
    )

    assert outcome is claude_native._AttachOutcome.DETACHED, (
        f"expected DETACHED outcome on 4405 close, got {outcome!r}; the "
        "launcher would otherwise tear down the still-live runner"
    )
    assert len(attach.calls) == 1, (
        f"expected 1 attach call on detach close, got {len(attach.calls)}; "
        "the loop is reconnecting and snapping the user back into the session"
    )


@pytest.mark.asyncio
async def test_attach_with_reconnect_reports_exited_on_terminal_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A 4404 terminal-gone close reports ``EXITED`` (not ``DETACHED``).

    Pins the complement of the 4405 case: a genuinely-dead terminal
    must let the launcher tear the runner down, so the outcome must not
    be confused with a detach.
    """
    monkeypatch.setattr(claude_native, "_sleep", _noop_sleep)
    attach = _ScriptedAttach(script=[_make_connection_closed(WS_CLOSE_TERMINAL_NOT_FOUND)])

    outcome = await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers={"Authorization": "Bearer tok"},
        recover=lambda: _noop_async(),
    )

    assert outcome is claude_native._AttachOutcome.EXITED, (
        f"expected EXITED outcome on 4404 close, got {outcome!r}"
    )


@pytest.mark.asyncio
async def test_attach_with_reconnect_invokes_recover_between_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The recovery callback fires once between each pair of attach
    attempts but NOT before the first attempt. Otherwise a healthy
    session would needlessly bounce its runner on first connect.
    """
    monkeypatch.setattr(claude_native, "_sleep", _noop_sleep)
    recover_calls: list[int] = []

    async def _recover() -> None:
        """
        Record this recovery firing. The body must remain a no-op so
        the test exercises only the loop's call shape.
        """
        recover_calls.append(len(recover_calls) + 1)

    attach = _ScriptedAttach(
        script=[
            _make_connection_closed(1011),  # attempt 1: fail
            _make_connection_closed(1011),  # attempt 2: fail
            True,  # attempt 3: user exit, loop terminates
        ],
    )

    await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers={"Authorization": "Bearer tok"},
        recover=_recover,
    )

    # Three attaches, two recoveries. Recovery fires before attempts 2
    # and 3 only — never before attempt 1. If recover_calls is 3, the
    # loop is calling recover on first connect (wasteful, breaks the
    # local-server flow if it ever wires recover in). If 1, the loop
    # is only calling recover on the first failure, leaving subsequent
    # retries without runner / binding recovery.
    assert len(attach.calls) == 3
    assert len(recover_calls) == 2, (
        f"expected 2 recovery calls (between attempts 1→2 and 2→3), got {len(recover_calls)}"
    )


@pytest.mark.asyncio
async def test_attach_with_reconnect_recovery_failure_is_non_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A raising recovery callback is logged and the loop still retries
    the attach. Otherwise a transient SDK / network hiccup in the
    recovery path (token refresh, runner subprocess startup race)
    would permanently kill the session even though the underlying
    server bounce had recovered.
    """
    monkeypatch.setattr(claude_native, "_sleep", _noop_sleep)
    recover_calls = 0

    async def _flaky_recover() -> None:
        """
        Raise on the first call, succeed afterwards. Mirrors a
        token-refresh transient hiccup.
        """
        nonlocal recover_calls
        recover_calls += 1
        if recover_calls == 1:
            raise RuntimeError("transient: token refresh failed")

    attach = _ScriptedAttach(
        script=[
            _make_connection_closed(1011),  # attempt 1: fail
            _make_connection_closed(1011),  # attempt 2: fail (after flaky recover)
            True,  # attempt 3: user exit
        ],
    )

    await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers={"Authorization": "Bearer tok"},
        recover=_flaky_recover,
    )

    # The loop must keep attempting attaches even after the first
    # recovery raised. If attach.calls is 1, the recovery's exception
    # propagated and killed the session — exactly the brittleness this
    # test guards against.
    assert len(attach.calls) == 3
    assert recover_calls == 2


@pytest.mark.asyncio
async def test_attach_with_reconnect_recover_none_does_not_retry_on_clean_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When ``recover=None`` (local-server flow), the loop is a single-shot:
    a clean server-side close ends the wrapper.

    Rationale: the local-server flow owns the server subprocess via
    ``_start_local_server``. If that server dies, there is nothing
    to reconnect to — retrying would just spin forever against a dead
    port. The remote-server flow is the one that wires a recover
    callback and gets reconnection.
    """
    monkeypatch.setattr(claude_native, "_sleep", _noop_sleep)
    # First attach returns False (server-initiated clean close). With
    # recover=None the loop must NOT make a second attempt — even
    # though False would normally mean "server bounce, reconnect".
    attach = _ScriptedAttach(script=[False])

    await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers={"Authorization": "Bearer tok"},
        recover=None,
    )

    assert len(attach.calls) == 1, (
        f"expected 1 attach call when recover=None, got {len(attach.calls)}; "
        "the loop is retrying without a recovery callback — the local-server "
        "flow would spin forever against a dead local server"
    )


@pytest.mark.asyncio
async def test_attach_with_reconnect_recover_none_propagates_websocket_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    With ``recover=None`` a WebSocket error propagates so the
    local-server flow sees the failure and exits with a meaningful
    message instead of silently spinning. The 4404 terminal-gone
    sentinel is the one exception that still returns cleanly because
    it represents end-of-session, not a recoverable error.
    """
    monkeypatch.setattr(claude_native, "_sleep", _noop_sleep)
    attach = _ScriptedAttach(script=[_make_connection_closed(1011)])

    # Without a recovery story, an abnormal close is an error the
    # caller must see. Suppressing it would mask the failure mode.
    with pytest.raises(ConnectionClosedError):
        await claude_native._attach_with_reconnect(
            attach=attach,
            attach_url="wss://example.com/attach",
            headers={"Authorization": "Bearer tok"},
            recover=None,
        )

    assert len(attach.calls) == 1


@pytest.mark.asyncio
async def test_attach_with_reconnect_recover_none_still_returns_on_terminal_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Even without a recovery callback, the 4404 close code must end the
    loop cleanly. That code means the terminal resource is gone — a
    normal end of session — so the wrapper exits without surfacing an
    error to the caller.
    """
    monkeypatch.setattr(claude_native, "_sleep", _noop_sleep)
    attach = _ScriptedAttach(script=[_make_connection_closed(WS_CLOSE_TERMINAL_NOT_FOUND)])

    # Returns cleanly — no exception escapes.
    await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers={"Authorization": "Bearer tok"},
        recover=None,
    )

    assert len(attach.calls) == 1


@pytest.mark.asyncio
async def test_attach_with_reconnect_caps_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Exponential backoff is capped at ``_ATTACH_MAX_RECONNECT_DELAY_S``.
    A misconfigured cap (or an off-by-one in the doubling math) could
    grow the delay unboundedly, making the wrapper effectively dead
    after a few transient failures.
    """
    sleeps: list[float] = []

    async def _capture_sleep(delay: float) -> None:
        """
        Capture the delay each backoff step requests, without
        actually waiting.

        :param delay: Sleep argument passed by the reconnect loop.
        """
        sleeps.append(delay)

    monkeypatch.setattr(claude_native, "_sleep", _capture_sleep)
    # Long enough script to exercise the cap. Initial 0.5s doubles to
    # 1, 2, 4, then caps at 5 (the max). 10 failures is enough to see
    # the cap take effect multiple times.
    attach = _ScriptedAttach(script=[_make_connection_closed(1011)] * 10 + [True])

    await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers={"Authorization": "Bearer tok"},
        recover=lambda: _noop_async(),
    )

    # The first sleep is the initial delay; each subsequent is at
    # most _ATTACH_MAX_RECONNECT_DELAY_S. The cap is what prevents
    # runaway exponential growth — if it's broken the last entry
    # would be 256s or more.
    assert sleeps[0] == claude_native._ATTACH_INITIAL_RECONNECT_DELAY_S
    assert all(s <= claude_native._ATTACH_MAX_RECONNECT_DELAY_S for s in sleeps), (
        f"backoff exceeded cap {claude_native._ATTACH_MAX_RECONNECT_DELAY_S}: {sleeps}"
    )
    # And the cap is actually reached — proves the doubling logic
    # ran far enough to hit the ceiling at least once.
    assert sleeps[-1] == claude_native._ATTACH_MAX_RECONNECT_DELAY_S


# ---------------------------------------------------------------------------
# Headers-mutated-in-place tests
#
# The recover callback was changed to mutate
# the shared headers dict in place (``clear() + update()``) rather
# than rebind the nonlocal name. The reconnect loop holds the dict
# reference, so an in-place mutation is the only way the next WS
# handshake sees the refreshed bearer. These tests guard that
# invariant — they would fail under the original "rebind" shape.
# ---------------------------------------------------------------------------


@dataclass
class _HeaderRecordingAttach:
    """
    Attach fake that snapshots the headers dict it received per call.

    :param outcomes: One outcome per call — ``True`` for user exit,
        ``False`` for server-initiated close, or an exception to raise.
    :param header_snapshots: One snapshot per call, captured by
        copy so later in-place mutations of the upstream dict don't
        retroactively change earlier records.
    """

    outcomes: list[bool | BaseException]
    header_snapshots: list[dict[str, str]] = field(default_factory=list)

    async def __call__(self, attach_url: str, *, headers: dict[str, str]) -> bool:
        """
        :param attach_url: Ignored — captured by the integration test
            but irrelevant to this header-focused fake.
        :param headers: Headers dict the reconnect loop forwards.
            Snapshotted by ``dict(...)`` so a subsequent mutation
            doesn't poison this record.
        :returns: Next scripted outcome.
        """
        del attach_url
        self.header_snapshots.append(dict(headers))
        outcome = self.outcomes[len(self.header_snapshots) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.mark.asyncio
async def test_attach_with_reconnect_sees_in_place_header_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The reconnect loop's next attach call sees a header dict mutated
    in place by ``recover``.

    An earlier version had a real bug here: ``_recover`` rebinds the
    nonlocal ``headers`` variable in its closure scope, but the
    reconnect loop received the *original* dict reference at start
    time. A rotated Databricks bearer would not reach the new WS
    handshake — every reconnect would fail with 401 and the loop
    would spin forever printing "reconnecting...".

    The fix is to mutate the dict (``clear() + update()``). This
    test sets up an attach that fails once with a transient close,
    runs a recover that mutates the shared dict, and asserts that
    the *second* attach call observes the mutated dict.

    Failing this test means the bearer-rotation regression is back.
    """
    monkeypatch.setattr(claude_native, "_sleep", _noop_sleep)
    headers = {"Authorization": "Bearer original"}
    attach = _HeaderRecordingAttach(
        outcomes=[_make_connection_closed(1011), True],
    )

    async def _recover_mutates() -> None:
        """
        Mutate the *headers* dict in place. The fix expects this
        pattern; a rebinding shape would not propagate.
        """
        headers.clear()
        headers["Authorization"] = "Bearer refreshed"

    await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers=headers,
        recover=_recover_mutates,
    )

    # First attach used the original bearer (call shape sanity).
    assert attach.header_snapshots[0] == {"Authorization": "Bearer original"}, (
        f"first attach should see the original bearer, got {attach.header_snapshots[0]}"
    )
    # Second attach must see the refreshed bearer. If this is still
    # "Bearer original", the recover callback's mutation did not
    # propagate to the loop's view of headers — exactly the bug
    # the PR review caught.
    assert attach.header_snapshots[1] == {"Authorization": "Bearer refreshed"}, (
        f"second attach should see the mutated bearer, got {attach.header_snapshots[1]}"
    )


# ---------------------------------------------------------------------------
# Terminal-gone probe tests
#
# A normal Claude exit (tmux ends
# cleanly with code 1000) was indistinguishable from a server bounce,
# the loop got a post-close probe that GETs the terminal resource
# and ends the loop when the resource reports gone/stopped.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_attach_with_reconnect_exits_when_probe_says_terminal_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A clean server-side close (no exception) plus a probe response of
    "terminal gone" ends the loop. Without the probe the loop would
    treat that close as a server bounce and reconnect forever — the
    exact failure mode the manual REPL verification hit when tmux
    exited because Claude quit.
    """
    monkeypatch.setattr(claude_native, "_sleep", _noop_sleep)
    # Two clean closes. If the probe returns True after the first one,
    # the loop must exit and the second call must never happen.
    attach = _ScriptedAttach(script=[False, False])

    async def _gone_probe(**kwargs: Any) -> bool:
        """Pretend the Omnigent reports the terminal stopped."""
        del kwargs
        return True

    monkeypatch.setattr(claude_native, "_is_terminal_resource_gone", _gone_probe)

    await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers={"Authorization": "Bearer tok"},
        recover=lambda: _noop_async(),
        base_url="https://example.com",
        session_id="conv_abc",
        terminal_id="terminal_claude_main",
    )

    # Exactly one attach — the probe after that call said the
    # terminal is gone, so the loop returned without retrying.
    # A second attach would mean the probe is being ignored and
    # the wrapper is spinning against a dead terminal.
    assert len(attach.calls) == 1, (
        f"expected 1 attach call when probe reports terminal gone, "
        f"got {len(attach.calls)}; the terminal-gone probe is not "
        "ending the loop"
    )


@pytest.mark.asyncio
async def test_attach_with_reconnect_reconnects_when_probe_says_terminal_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A clean close plus a probe response showing the terminal is still
    running keeps the loop alive. The complementary path to the
    previous test — without it the loop would short-circuit even when
    the cause was a server bounce that the terminal will survive.
    """
    monkeypatch.setattr(claude_native, "_sleep", _noop_sleep)
    # First attach: clean close → probe → still alive → retry.
    # Second attach: user exits, loop terminates.
    attach = _ScriptedAttach(script=[False, True])

    async def _alive_probe(**kwargs: Any) -> bool:
        """Pretend the Omnigent reports the terminal still running."""
        del kwargs
        return False

    monkeypatch.setattr(claude_native, "_is_terminal_resource_gone", _alive_probe)

    await claude_native._attach_with_reconnect(
        attach=attach,
        attach_url="wss://example.com/attach",
        headers={"Authorization": "Bearer tok"},
        recover=lambda: _noop_async(),
        base_url="https://example.com",
        session_id="conv_abc",
        terminal_id="terminal_claude_main",
    )

    # Two attach calls — first was a clean close, probe said the
    # terminal is alive, so the loop reconnected. The second
    # (user exit) ended the loop. If only 1, the loop is treating
    # any clean close as terminal-gone, which would prematurely end
    # sessions that just hit a server bounce.
    assert len(attach.calls) == 2


@pytest.mark.asyncio
async def test_is_terminal_resource_gone_reports_404_as_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The probe treats HTTP 404 as definitive evidence the resource is
    gone. The wrapper uses this signal to end the loop instead of
    reconnecting against a session whose terminal was destroyed.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        """Mock the terminal GET to return 404."""
        del request
        return httpx.Response(404, json={"detail": "not found"})

    real_client_cls = httpx.AsyncClient
    transport = httpx.MockTransport(handler)

    def _mock_client_cls(**kwargs: Any) -> httpx.AsyncClient:
        """
        Return a real AsyncClient bound to the mock transport.

        Captures *real_client_cls* before the patch so this factory
        does not recurse into the patched name when constructing
        the underlying client.
        """
        kwargs.pop("transport", None)
        return real_client_cls(transport=transport, **kwargs)

    monkeypatch.setattr(claude_native.httpx, "AsyncClient", _mock_client_cls)

    gone = await claude_native._is_terminal_resource_gone(
        base_url="https://example.com",
        headers={"Authorization": "Bearer tok"},
        session_id="conv_abc",
        terminal_id="terminal_claude_main",
    )

    assert gone is True


@pytest.mark.asyncio
async def test_is_terminal_resource_gone_reports_running_false_as_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The probe treats ``metadata.running == False`` as definitive evidence
    the terminal is stopped. This is the runner-side signal for "tmux
    exited, the resource still exists but the process is dead" — the
    wrapper uses it to end cleanly after a normal Claude exit.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        """Mock the GET to return 200 with running=False."""
        del request
        return httpx.Response(
            200,
            json={
                "id": "terminal_claude_main",
                "type": "terminal",
                "metadata": {"running": False},
            },
        )

    real_client_cls = httpx.AsyncClient
    transport = httpx.MockTransport(handler)

    def _mock_client_cls(**kwargs: Any) -> httpx.AsyncClient:
        """Real AsyncClient bound to the mock transport; see above."""
        kwargs.pop("transport", None)
        return real_client_cls(transport=transport, **kwargs)

    monkeypatch.setattr(claude_native.httpx, "AsyncClient", _mock_client_cls)

    gone = await claude_native._is_terminal_resource_gone(
        base_url="https://example.com",
        headers={"Authorization": "Bearer tok"},
        session_id="conv_abc",
        terminal_id="terminal_claude_main",
    )

    assert gone is True


@pytest.mark.asyncio
async def test_is_terminal_resource_gone_treats_transport_errors_as_not_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A bouncing server (HTTP unreachable) must not be misread as
    "terminal gone" — that would end the loop right when it should
    be retrying the WS attach against the new server.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        """Simulate a server still down by raising ConnectError."""
        del request
        raise httpx.ConnectError("connection refused")

    real_client_cls = httpx.AsyncClient
    transport = httpx.MockTransport(handler)

    def _mock_client_cls(**kwargs: Any) -> httpx.AsyncClient:
        """Real AsyncClient bound to the mock transport; see above."""
        kwargs.pop("transport", None)
        return real_client_cls(transport=transport, **kwargs)

    monkeypatch.setattr(claude_native.httpx, "AsyncClient", _mock_client_cls)

    gone = await claude_native._is_terminal_resource_gone(
        base_url="https://example.com",
        headers={"Authorization": "Bearer tok"},
        session_id="conv_abc",
        terminal_id="terminal_claude_main",
    )

    # False means "keep retrying" — the loop tries the attach again,
    # and either the attach succeeds (server is back) or it fails
    # with 4404 (terminal really is gone) and exits authoritatively.
    assert gone is False


# ---------------------------------------------------------------------------
# Integration test: real WebSocket server + real attach_local_terminal
#
# Drives the actual ``attach_local_terminal`` function against a real
# ``websockets.serve`` server we control. The server "bounces" by
# closing the connection mid-session; the test verifies the reconnect
# loop reconnects to the second incarnation and that the recovery
# callback fires. This is the closest-to-real-world test that does
# not need tmux / a real Claude binary.
# ---------------------------------------------------------------------------


@dataclass
class _FakeTerminalServer:
    """
    Minimal echo WebSocket server stand-in for the Omnigent terminal-attach
    route. Tracks accept counts and supports a coordinated "bounce".

    :param accept_count: Number of WS connections accepted so far.
        Tests assert on this to prove the client reconnected.
    :param close_codes: List of close codes the server should send,
        one per connection, in order. ``None`` keeps the connection
        open until the test releases it.
    :param release_event: Event that, when set, releases all currently
        open server-side connections (so the test can wind down).
    :param port: Actual port the server bound to. Populated by
        :func:`_run_fake_ws_server` after the server starts so tests
        avoid the bind→use race of allocating a port separately and
        passing it to ``websockets.serve``.
    """

    accept_count: int = 0
    close_codes: list[int | None] = field(default_factory=list)
    close_after: asyncio.Event | None = None
    output_frames: tuple[bytes, ...] = ()
    release_event: asyncio.Event = field(default_factory=asyncio.Event)
    port: int = 0


async def _run_fake_ws_server(state: _FakeTerminalServer) -> Any:
    """
    Start a websockets server that follows *state*'s close-code script.

    Each accepted connection bumps ``state.accept_count``, reads its
    close code from ``state.close_codes`` (by accept ordering), and
    either closes immediately with that code or holds the socket until
    ``state.release_event`` is set. The server binds to port 0 so the
    OS picks a guaranteed-free port; the assigned port is written back
    to ``state.port``. Avoids the race where a separate ``socket.bind``
    + ``getsockname`` releases the port before ``websockets.serve``
    rebinds.

    :param state: Shared server state. The test inspects it after each
        client attempt to assert on reconnect counts.
    :returns: The websockets server object so the caller can close it.
    """

    async def handler(ws: Any) -> None:
        """
        Per-connection handler. Captured close-code script governs
        whether to bounce immediately or hold the socket.

        :param ws: Connected websockets server-side connection.
        """
        attempt = state.accept_count
        state.accept_count += 1
        # Drain the initial resize frame attach_local_terminal sends
        # right after handshake so the test can rely on a stable
        # connection state before exercising bounce/EOF behavior.
        # ConnectionClosed surfaces immediately if the peer is already
        # closing; TimeoutError fires when the peer holds the socket
        # without sending anything (legitimate when the test scripts
        # a 1.0s probe before driving more behavior).
        with contextlib.suppress(asyncio.TimeoutError, ConnectionClosedError):
            await asyncio.wait_for(ws.recv(), timeout=1.0)
        for frame in state.output_frames:
            await ws.send(frame)
        if attempt < len(state.close_codes):
            code = state.close_codes[attempt]
            if code is not None:
                if state.close_after is not None:
                    await state.close_after.wait()
                await ws.close(code=code, reason="bounce")
                return
        # No scripted close → hold open until released.
        await state.release_event.wait()
        await ws.close(code=1000, reason="test done")

    server = await websockets.serve(handler, "127.0.0.1", 0)
    # ``server.sockets`` lists every bound listener; we asked for one
    # so index [0] is safe. Index [1] of the address tuple is the port.
    state.port = server.sockets[0].getsockname()[1]
    return server


@pytest.mark.asyncio
async def test_attach_reconnects_through_real_websocket_bounce(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    End-to-end: a real ``attach_local_terminal`` reconnects after the
    server closes its WebSocket mid-session.

    This is the regression test for the reconnect loop. The bug:
    ``omnigent claude`` exited after the first WebSocket close, so
    a server redeploy ended the user's Claude session. The fix wraps
    the attach in a reconnect loop guarded by a recovery callback;
    this test drives that loop against a real websockets server that
    closes its first two connections with codes a Databricks Apps
    redeploy can produce (4500 internal-error, then 1011
    server-error). The third connection holds open until the test's
    stdin pipe sends EOF, simulating the user pressing Ctrl+D.

    What would fail without the fix:
    - ``attach_local_terminal`` returns after the first close
    - ``_attach_with_reconnect`` is absent or never re-enters attach
    - the test would see ``accept_count == 1`` and the recover
      callback never fired

    What the assertions prove:
    - ``accept_count == 3`` proves the client reconnected twice
    - ``recover_calls == 2`` proves the recovery callback fires
      between attempts (not before the first attempt)
    - the call returns cleanly with no exception, proving the
      stdin-EOF path still terminates the loop correctly
    """
    # Patch the production backoff helper to a no-op so CI is not
    # paying 0.5 + 1.0s of real wall time per reconnect. The real
    # ``websockets`` round-trip is what this test exercises; the
    # backoff is unit-tested separately.
    monkeypatch.setattr(claude_native, "_sleep", _noop_sleep)
    state = _FakeTerminalServer(
        # Two bounces, then hold open until stdin EOF.
        # 4500 = WS_CLOSE_INTERNAL_ERROR (also a code the server route
        # uses when the runner tunnel factory fails on a stale
        # registration after restart). 1011 = stock server-error.
        close_codes=[4500, 1011, None],
    )
    server = await _run_fake_ws_server(state)

    # Pipe pair for stdin: we write EOF to the write end when we want
    # the attach loop to terminate cleanly. attach_local_terminal
    # treats EOF as user-initiated exit and returns True.
    stdin_r, stdin_w = os.pipe()
    # Stdout pipe: attach_local_terminal writes received WS frames to
    # this fd. We don't actually consume; the os.write just needs a
    # valid descriptor that won't block on its kernel buffer for the
    # small amount of data this test sends (none).
    stdout_r, stdout_w = os.pipe()

    recover_calls: list[int] = []

    async def _recover() -> None:
        """
        No-op recovery for the test — the fake server already accepts
        any reconnect attempt, so there is no runner subprocess to
        restart. We only count invocations to prove the recovery hook
        is wired into the loop.
        """
        recover_calls.append(1)

    async def _drive_eof_after_two_bounces() -> None:
        """
        Wait until the third connection has been accepted, then send
        EOF down stdin so the attach loop terminates cleanly.
        """
        for _ in range(50):
            if state.accept_count >= 3:
                # The third connection is the holding one. Closing
                # the write end of the stdin pipe sends EOF to the
                # reader inside attach_local_terminal.
                os.close(stdin_w)
                return
            await asyncio.sleep(0.05)
        raise AssertionError(
            f"server did not see 3 connections within 2.5s; accept_count={state.accept_count}"
        )

    eof_task = asyncio.create_task(_drive_eof_after_two_bounces())

    async def _attach_with_pipes(attach_url: str, *, headers: dict[str, str]) -> bool:
        """
        Wrap :func:`attach_local_terminal` so the reconnect loop's
        attach signature matches while we still pass test pipes for
        stdin/stdout.

        :param attach_url: URL the reconnect loop hands in. Stable
            across attempts.
        :param headers: Headers the reconnect loop hands in.
        :returns: Forwarded value from
            :func:`attach_local_terminal`.
        """
        return await claude_native.attach_local_terminal(
            attach_url,
            headers=headers,
            stdin_fd=stdin_r,
            stdout_fd=stdout_w,
        )

    try:
        await claude_native._attach_with_reconnect(
            attach=_attach_with_pipes,
            attach_url=f"ws://127.0.0.1:{state.port}/attach",
            headers={},
            recover=_recover,
            # base_url/session_id/terminal_id deliberately omitted —
            # the fake server has no /v1/sessions/... HTTP endpoint
            # to probe, so the terminal-gone probe must be inactive
            # for this test. Stdin EOF still drives the clean exit.
        )
    finally:
        # Best-effort cleanup. ``stdin_w`` may already be closed —
        # the EOF driver closes it as part of the success path — so
        # suppress the resulting OSError on the duplicate close. The
        # other three descriptors are owned by this test and stay open
        # until here.
        with contextlib.suppress(OSError):
            os.close(stdin_w)
        os.close(stdin_r)
        os.close(stdout_w)
        os.close(stdout_r)
        state.release_event.set()
        await eof_task
        server.close()
        await server.wait_closed()

    # Three accepts = two failed/bounced + one successful that
    # received the EOF. The fix's whole point is that the wrapper
    # survives the first two bounces; if accept_count is 1, the
    # reconnect loop is missing and the user-reported bug is back.
    assert state.accept_count == 3, (
        f"expected 3 server-side accepts (2 bounces + 1 final), "
        f"got {state.accept_count}; the reconnect loop did not "
        "reconnect after the server-side close"
    )
    # Two recoveries — once before each reconnect attempt, never
    # before the first attempt. A count of 3 would mean the loop is
    # calling recover unnecessarily on first connect.
    assert len(recover_calls) == 2, (
        f"expected 2 recovery callbacks between attempts, got {len(recover_calls)}"
    )


@pytest.mark.asyncio
async def test_attach_exits_on_real_websocket_close_with_4404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    End-to-end: a real ``attach_local_terminal`` exits the reconnect
    loop on a 4404 server close instead of spinning.

    Regression for the user-reported endless ``Claude session
    connection closed by server; reconnecting...`` loop when claude
    exits inside tmux. The server bridge now closes with
    ``WS_CLOSE_TERMINAL_NOT_FOUND`` on PTY EOF; this test pins the
    client side. Before the fix, ``_websocket_to_stdout``'s
    ``async for message in ws`` swallowed the close, ``attach``
    returned normally, and the outer loop went down the "clean
    server close → retry" branch — forever.

    Asserts ``accept_count == 1`` and an empty ``recover_calls`` so a
    regression that retries even once surfaces here.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setattr(claude_native, "_sleep", _noop_sleep)
    state = _FakeTerminalServer(close_codes=[WS_CLOSE_TERMINAL_NOT_FOUND])
    server = await _run_fake_ws_server(state)

    stdin_r, stdin_w = os.pipe()
    stdout_r, stdout_w = os.pipe()

    recover_calls: list[int] = []

    async def _recover() -> None:
        """Track invocations; should never fire on a 4404 close."""
        recover_calls.append(1)

    async def _attach_with_pipes(attach_url: str, *, headers: dict[str, str]) -> bool:
        """Adapter so ``attach_local_terminal`` runs against the test pipes."""
        return await claude_native.attach_local_terminal(
            attach_url,
            headers=headers,
            stdin_fd=stdin_r,
            stdout_fd=stdout_w,
        )

    try:
        # Wrap in a timeout so a regression that loops doesn't hang CI.
        await asyncio.wait_for(
            claude_native._attach_with_reconnect(
                attach=_attach_with_pipes,
                attach_url=f"ws://127.0.0.1:{state.port}/attach",
                headers={},
                recover=_recover,
            ),
            timeout=5.0,
        )
    finally:
        os.close(stdin_w)
        os.close(stdin_r)
        os.close(stdout_w)
        os.close(stdout_r)
        state.release_event.set()
        server.close()
        await server.wait_closed()

    assert state.accept_count == 1, (
        f"Expected exactly 1 connection (loop exited on 4404), got {state.accept_count}. "
        "If >1, the client is not recognizing the 4404 close code and is retrying — "
        "the endless 'Claude session connection closed by server; reconnecting...' bug."
    )
    assert recover_calls == [], (
        f"Recover must not fire on a 4404 close; got {len(recover_calls)} call(s)."
    )


@pytest.mark.asyncio
async def test_read_fd_removes_reader_when_cancelled() -> None:
    loop = asyncio.get_running_loop()
    read_fd, write_fd = os.pipe()
    read_task = asyncio.create_task(claude_native._read_fd_with_reader(loop, read_fd))
    try:
        await asyncio.sleep(0)
        assert not read_task.done()
        read_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read_task

        assert not loop.remove_reader(read_fd), "cancelled read left a selector callback"
        os.write(write_fd, b"reconnected")
        assert (
            await asyncio.wait_for(
                claude_native._read_fd_with_reader(loop, read_fd), timeout=budget(1.0)
            )
            == b"reconnected"
        )
        assert not loop.remove_reader(read_fd)
    finally:
        read_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await read_task
        loop.remove_reader(read_fd)
        os.close(write_fd)
        os.close(read_fd)


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [b"input", b""], ids=["data", "eof"])
async def test_read_fd_removes_reader_after_reading(data: bytes) -> None:
    loop = asyncio.get_running_loop()
    read_fd, write_fd = os.pipe()
    try:
        if data:
            os.write(write_fd, data)
        os.close(write_fd)
        write_fd = -1

        assert (
            await asyncio.wait_for(
                claude_native._read_fd_with_reader(loop, read_fd), timeout=budget(1.0)
            )
            == data
        )
        assert not loop.remove_reader(read_fd)
    finally:
        loop.remove_reader(read_fd)
        if write_fd != -1:
            os.close(write_fd)
        os.close(read_fd)


@pytest.mark.asyncio
async def test_websocket_to_stdout_does_not_block_event_loop() -> None:
    """
    ``_websocket_to_stdout`` offloads the blocking ``os.write`` to a
    thread so the event loop stays responsive.

    Regression: the original implementation called ``os.write(stdout_fd,
    bytes(message))`` synchronously in an ``async for`` body. When the
    user's terminal couldn't render output fast enough, the write
    blocked the event loop and froze both input and output.

    This test verifies that a concurrent coroutine can progress while
    ``_websocket_to_stdout`` is writing.
    """
    stdout_r, stdout_w = os.pipe()
    progress_flag = asyncio.Event()

    class _FakeWS:
        """Minimal async-iterable that yields one binary frame."""

        def __init__(self) -> None:
            self._sent = False
            self.close_code: int | None = None

        def __aiter__(self) -> _FakeWS:
            return self

        async def __anext__(self) -> bytes:
            if self._sent:
                raise StopAsyncIteration
            self._sent = True
            return b"ok"

    async def _set_flag() -> None:
        """Coroutine that proves the event loop is not blocked."""
        await asyncio.sleep(0)
        progress_flag.set()

    fake_ws = _FakeWS()
    try:
        flag_task = asyncio.create_task(_set_flag())
        await claude_native._websocket_to_stdout(fake_ws, stdout_w)
        await asyncio.wait_for(flag_task, timeout=2.0)
        assert progress_flag.is_set()

        os.close(stdout_w)
        stdout_w = -1
        received = os.read(stdout_r, 4096)
        assert received == b"ok"
    finally:
        if stdout_w != -1:
            os.close(stdout_w)
        os.close(stdout_r)


class _AttachWSStub:
    """
    Fake attach WebSocket for local terminal attach tests.

    :param output_frames: Binary terminal output frames to emit before
        blocking forever, e.g. ``[b"tail"]``.
    """

    def __init__(self, output_frames: list[bytes] | None = None) -> None:
        """
        Initialize captured frames and scripted output.

        :param output_frames: Binary terminal output frames to emit
            before blocking forever, e.g. ``[b"tail"]``.
        """
        self.close_code: int | None = None
        self.close_calls: list[tuple[int, str]] = []
        self.sent: list[str | bytes] = []
        self._output_frames = list(output_frames or [])

    def __aiter__(self) -> _AttachWSStub:
        """
        Return the async iterator object.

        :returns: This fake WebSocket.
        """
        return self

    async def __anext__(self) -> bytes:
        """
        Emit scripted frames, then block until cancelled.

        :returns: Next scripted binary terminal output frame.
        """
        if self._output_frames:
            return self._output_frames.pop(0)
        await asyncio.Future()
        raise AssertionError("unreachable")

    async def send(self, data: str | bytes) -> None:
        """
        Record client-to-server frames.

        :param data: Frame sent by the attach client.
        :returns: None.
        """
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """
        Record local close calls.

        :param code: WebSocket close code.
        :param reason: WebSocket close reason.
        :returns: None.
        """
        self.close_code = code
        self.close_calls.append((code, reason))


class _AttachWSContext:
    """
    Async context manager yielding a fake attach WebSocket.

    :param ws: Fake WebSocket to yield.
    """

    def __init__(self, ws: _AttachWSStub) -> None:
        """
        Create the context manager.

        :param ws: Fake WebSocket to yield.
        """
        self._ws = ws

    async def __aenter__(self) -> _AttachWSStub:
        """
        Enter and yield the fake WebSocket.

        :returns: Fake WebSocket.
        """
        return self._ws

    async def __aexit__(self, exc_type, exc, tb) -> None:
        """
        Exit the fake WebSocket context.

        :param exc_type: Exception type, if any.
        :param exc: Exception instance, if any.
        :param tb: Exception traceback, if any.
        :returns: None.
        """


@pytest.mark.asyncio
async def test_attach_local_terminal_closes_ws_when_terminal_probe_reports_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The client can exit without waiting for server WS close propagation.

    The terminal resource GET can report stopped before the attach
    WebSocket close frame reaches the CLI. When the optional probe
    reports gone, ``attach_local_terminal`` should close the local WS
    and return instead of waiting for ``_websocket_to_stdout`` to see a
    peer close.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    fake_ws = _AttachWSStub(output_frames=[b"tail"])
    monkeypatch.setattr(
        claude_native,
        "_websocket_connect",
        lambda attach_url, *, headers: _AttachWSContext(fake_ws),
    )

    probe_calls = 0

    async def terminal_gone_probe() -> bool:
        """
        Report the terminal gone on the first watcher probe.

        :returns: ``True``.
        """
        nonlocal probe_calls
        probe_calls += 1
        return True

    stdin_r, stdin_w = os.pipe()
    stdout_r, stdout_w = os.pipe()
    try:
        user_requested_exit = await asyncio.wait_for(
            claude_native.attach_local_terminal(
                "ws://example.test/attach",
                headers={},
                stdin_fd=stdin_r,
                stdout_fd=stdout_w,
                terminal_gone_probe=terminal_gone_probe,
                terminal_gone_watch_interval_s=0.01,
            ),
            timeout=1.0,
        )
        assert user_requested_exit is False
        assert probe_calls >= 1
        assert fake_ws.close_calls == [(1000, "terminal resource stopped")]

        os.close(stdout_w)
        stdout_w = -1
        stdout_output = os.read(stdout_r, 4096)
        assert stdout_output == b"tail"
    finally:
        os.close(stdin_w)
        os.close(stdin_r)
        if stdout_w != -1:
            os.close(stdout_w)
        os.close(stdout_r)


@pytest.mark.asyncio
@pytest.mark.parametrize("close_code", [WS_CLOSE_TERMINAL_DETACHED, 1013])
async def test_attach_local_terminal_drains_output_before_relay_close(close_code: int) -> None:
    """A peer close while stdout is blocked must preserve the buffered tail and close code."""
    probing = asyncio.Event()
    watcher_done = asyncio.Event()
    state = _FakeTerminalServer(
        close_codes=[close_code], close_after=probing, output_frames=(b"x" * (512 * 1024), b"tail")
    )
    server = await _run_fake_ws_server(state)

    async def probe() -> bool:
        if not probing.is_set():
            watcher = asyncio.current_task()
            assert watcher is not None
            watcher.add_done_callback(lambda _: watcher_done.set())
            probing.set()
        return False

    stdin_r, stdin_w = os.pipe()
    stdout_r, stdout_w = os.pipe()
    attach = asyncio.create_task(
        claude_native.attach_local_terminal(
            f"ws://127.0.0.1:{state.port}/attach",
            headers={},
            stdin_fd=stdin_r,
            stdout_fd=stdout_w,
            terminal_gone_probe=probe,
            terminal_gone_watch_interval_s=0.01,
        )
    )
    try:
        with os.fdopen(stdout_r, "rb") as stdout:
            with os.fdopen(stdout_w, "wb"):
                # The first frame fills the pipe. Leave the tail queued until the watcher exits.
                await asyncio.wait_for(watcher_done.wait(), timeout=budget(2))
                output = asyncio.create_task(asyncio.to_thread(stdout.read))
                with pytest.raises(ConnectionClosedError) as closed:
                    await asyncio.wait_for(attach, timeout=budget(2))
                assert closed.value.rcvd is not None and closed.value.rcvd.code == close_code
            assert await output == b"".join(state.output_frames)
    finally:
        attach.cancel()
        await asyncio.gather(attach, return_exceptions=True)
        os.close(stdin_r)
        os.close(stdin_w)
        probing.set()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("swallow_all_cancels", [False, True])
async def test_attach_local_terminal_propagates_relay_close_during_offline_probe(
    monkeypatch: pytest.MonkeyPatch,
    swallow_all_cancels: bool,
) -> None:
    """A 503 probe that consumes cancellation must not block or outlive reconnect."""
    probing = asyncio.Event()
    release_probe = asyncio.Event()
    get_calls = 0
    watcher: asyncio.Task[Any] | None = None
    state = _FakeTerminalServer(close_codes=[1011], close_after=probing)
    server = await _run_fake_ws_server(state)

    async def offline_get(client: httpx.AsyncClient, path: str) -> httpx.Response:
        """Model AnyIO consuming the attach cancellation during TCP connect."""
        nonlocal get_calls, watcher
        get_calls += 1
        if not probing.is_set():
            watcher = asyncio.current_task()
            probing.set()
            cancellations = 0
            while not release_probe.is_set():
                try:
                    await release_probe.wait()
                except asyncio.CancelledError:
                    cancellations += 1
                    if cancellations > 1 and not swallow_all_cancels:
                        raise
        return httpx.Response(503)

    monkeypatch.setattr(httpx.AsyncClient, "get", offline_get)

    async def probe() -> bool:
        """Use the same terminal status check as the reconnect loop."""
        return await claude_native._is_terminal_resource_gone(
            base_url="http://127.0.0.1", headers={}, session_id="session", terminal_id="term"
        )

    stdin_r, stdin_w = os.pipe()
    attach = asyncio.create_task(
        claude_native.attach_local_terminal(
            f"ws://127.0.0.1:{state.port}/attach",
            headers={},
            stdin_fd=stdin_r,
            terminal_gone_probe=probe,
            terminal_gone_watch_interval_s=0.01,
        )
    )
    try:
        done, _ = await asyncio.wait({attach}, timeout=budget(2))
        assert attach in done, "relay closed but attach is still waiting for the watcher"
        with pytest.raises(ConnectionClosedError) as closed:
            attach.result()
        assert closed.value.rcvd is not None and closed.value.rcvd.code == 1011
        assert watcher is not None
        release_probe.set()
        await asyncio.wait({watcher}, timeout=budget(1))
        if swallow_all_cancels:
            assert watcher.done(), "watcher kept polling after attach returned"
            watcher.result()
            assert get_calls == 1
        else:
            assert watcher.cancelled()
    finally:
        release_probe.set()
        if watcher is not None:
            watcher.cancel()
        attach.cancel()
        await asyncio.gather(attach, return_exceptions=True)
        os.close(stdin_r)
        os.close(stdin_w)
        probing.set()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_attach_local_terminal_surfaces_terminal_probe_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Unexpected terminal-gone probe failures fail the attach call.

    The normal probe helper catches expected HTTP and transport
    failures itself. If another error escapes the probe, the attach
    path should not silently keep waiting on the old server-close path.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    fake_ws = _AttachWSStub()
    monkeypatch.setattr(
        claude_native,
        "_websocket_connect",
        lambda attach_url, *, headers: _AttachWSContext(fake_ws),
    )

    async def terminal_gone_probe() -> bool:
        """
        Raise an unexpected probe failure.

        :raises RuntimeError: Always, to verify fail-loud behavior.
        """
        raise RuntimeError("probe broke")

    stdin_r, stdin_w = os.pipe()
    stdout_r, stdout_w = os.pipe()
    try:
        with pytest.raises(RuntimeError, match="probe broke"):
            await asyncio.wait_for(
                claude_native.attach_local_terminal(
                    "ws://example.test/attach",
                    headers={},
                    stdin_fd=stdin_r,
                    stdout_fd=stdout_w,
                    terminal_gone_probe=terminal_gone_probe,
                    terminal_gone_watch_interval_s=0.01,
                ),
                timeout=1.0,
            )
        assert fake_ws.close_calls == []
    finally:
        os.close(stdin_w)
        os.close(stdin_r)
        os.close(stdout_w)
        os.close(stdout_r)


def test_websocket_connect_sets_short_close_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Native-Claude attach does not inherit websockets' long close timeout.

    The close handshake runs after the terminal resource has already
    gone away, so a long default timeout shows up to users as process
    termination lag. This test pins the explicit timeout passed to the
    WebSocket client factory.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    captured: dict[str, Any] = {}
    sentinel = object()

    def fake_connect(url: str, **kwargs: Any) -> object:
        """
        Capture WebSocket connect kwargs.

        :param url: WebSocket URL passed by the wrapper.
        :param kwargs: Keyword args passed to ``websockets.connect``.
        :returns: Sentinel context-manager object.
        """
        captured["url"] = url
        captured.update(kwargs)
        return sentinel

    monkeypatch.setattr(websockets, "connect", fake_connect)

    result = claude_native._websocket_connect(
        "wss://example.com/attach",
        headers={"Authorization": "Bearer tok"},
    )

    assert result is sentinel
    # A wss:// attach URL carries a verifying SSL context (asserted separately
    # since an SSLContext isn't equality-comparable to a literal).
    assert isinstance(captured.pop("ssl"), ssl.SSLContext)
    # The wrapper adds the first-party Origin sentinel alongside the
    # caller's auth header so the server's CSWSH origin guard admits this
    # non-browser attach client; the caller's bearer is preserved.
    assert captured == {
        "url": "wss://example.com/attach",
        "additional_headers": {
            "Authorization": "Bearer tok",
            "Origin": OMNIGENT_INTERNAL_WS_ORIGIN,
        },
        "user_agent_header": client_user_agent(),
        "close_timeout": claude_native._CLAUDE_ATTACH_WS_CLOSE_TIMEOUT_S,
    }


# ---------------------------------------------------------------------------
# Helpers for the reconnect tests above.
# ---------------------------------------------------------------------------


async def _noop_sleep(_delay: float) -> None:
    """
    Stand-in for :func:`asyncio.sleep` that returns immediately.

    The reconnect-loop tests must not pay the real backoff cost
    (0.5s → 5s); fast-forwarding the sleeps keeps the suite snappy
    while still exercising the loop's call shape.

    :param _delay: Ignored — kept for signature parity.
    """


async def _noop_async() -> None:
    """
    Awaitable no-op used as a default recover callback in tests that
    don't care about recovery semantics.
    """


# ── _strip_resume_from_claude_args ──────────────────────────


@pytest.mark.parametrize(
    "args,expected",
    [
        # Bare flag at end: strip just the flag.
        (("--foo", "--resume"), ("--foo",)),
        # Flag with value: strip both tokens, keep surrounding args.
        (("--foo", "--resume", "conv_x", "--bar"), ("--foo", "--bar")),
        # Short form.
        (("-r", "conv_x"), ()),
        # ``=``-form: strip the single token.
        (("--resume=conv_x", "tail"), ("tail",)),
        (("-r=conv_x",), ()),
        # Names containing "resume" but not the flag itself must be kept.
        (("--no-resume-here",), ("--no-resume-here",)),
        # Bare ``--resume`` followed by another flag: keep the next flag,
        # only the ``--resume`` token itself is stripped.
        (("--resume", "--print"), ("--print",)),
        (("-r", "--dangerously-skip-permissions"), ("--dangerously-skip-permissions",)),
        # An adjacent resume flag is still an option, not the preceding
        # optional value. Strip each occurrence before interpreting a value.
        (("--resume", "--resume", "conv_x", "--verbose"), ("--verbose",)),
        (("--resume", "-r=conv_x", "--model", "sonnet"), ("--model", "sonnet")),
        (("-r", "--resume=conv_x"), ()),
        (("--resume", "-r", "--resume", "-r", "conv_x"), ()),
        # Empty input is a no-op.
        ((), ()),
    ],
)
def test_strip_resume_from_claude_args_removes_recognized_forms(
    args: tuple[str, ...],
    expected: tuple[str, ...],
) -> None:
    """
    Defense-in-depth strip removes every ``--resume`` / ``-r`` form
    a user could route past Click. Names that merely contain the
    word ``resume`` (e.g. ``--no-resume-here``) MUST survive so we
    don't break unrelated upstream Claude flags. If this parametrize
    case fails, upstream Claude will see the Omnigent conv id and
    open its own picker against its native session-id namespace
    (the misroute's root cause).
    """
    assert claude_native._strip_resume_from_claude_args(args) == expected


# ── _resolve_cold_resume_args ───────────────────────────────


def _conversation_response_body(
    *,
    labels: dict[str, str],
    external_session_id: str | None,
) -> dict[str, Any]:
    """
    Build a minimal Omnigent ``GET /v1/sessions/{id}`` response body.

    The route returns the full ``SessionResponse`` shape; the
    cold-resume helper only reads two fields — ``labels`` and
    ``external_session_id`` — so the fixture stays small.

    :param labels: ``labels`` field for the response payload, e.g.
        ``{"omnigent.wrapper": "claude-code-native-ui"}``.
    :param external_session_id: ``external_session_id`` field or
        ``None``.
    :returns: JSON-encodable response dict.
    """
    return {
        "id": "conv_abc",
        "agent_id": "ag_test",
        "status": "idle",
        "created_at": 1,
        "labels": labels,
        "external_session_id": external_session_id,
    }


def _items_response_body(
    items: list[dict[str, Any]],
    *,
    has_more: bool = False,
    last_id: str | None = None,
) -> dict[str, Any]:
    """
    Build a minimal Omnigent item-list response body.

    :param items: Session item dicts returned in ``data``.
    :param has_more: Whether a following page exists.
    :param last_id: Cursor for the final item in this page, e.g.
        ``"msg_abc123"``.
    :returns: JSON-encodable paginated list response.
    """
    return {
        "object": "list",
        "data": items,
        "first_id": items[0]["id"] if items else None,
        "last_id": last_id or (items[-1]["id"] if items else None),
        "has_more": has_more,
    }


async def _httpx_client_with_canned_response(
    body: dict[str, Any] | None,
    status_code: int,
    items: list[dict[str, Any]] | None = None,
) -> httpx.AsyncClient:
    """
    Build an ``httpx.AsyncClient`` that returns one canned response.

    Used to drive :func:`_resolve_cold_resume_args` without standing
    up a real server. The handler ignores the URL, so the same
    canned reply works regardless of the conv id under test.

    :param body: JSON body to return; ``None`` for an empty body.
    :param status_code: HTTP status to return.
    :param items: Session items to return from the ``/items`` history
        fetch. Defaults to a single user message so cold resume has at
        least one record to synthesize — an empty history now makes
        ``_resolve_cold_resume_args`` decline ``--resume`` (launch
        fresh), so tests that exercise the ``--resume`` path must supply
        real history.
    :returns: Connected :class:`httpx.AsyncClient`.
    """
    history = (
        items
        if items is not None
        else [
            {
                "id": "msg_1",
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "hello"}],
            }
        ]
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        """
        Return the canned response for any incoming request.

        :param request: Incoming HTTP request (ignored).
        :returns: The canned :class:`httpx.Response`.
        """
        if request.url.path.endswith("/items"):
            return httpx.Response(200, json=_items_response_body(history))
        if body is None:
            return httpx.Response(status_code)
        return httpx.Response(status_code, json=body)

    transport = httpx.MockTransport(_handler)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


@pytest.mark.asyncio
async def test_resolve_cold_resume_args_injects_external_session_id(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Claude-native conv with external_session_id set yields
    ``("--resume", "<sid>")`` so the spawned terminal launches
    ``claude --resume <sid>`` and reattaches to the prior transcript.
    Without this, cold resume would launch fresh claude — the user
    would keep the Omnigent conv id but lose claude-side context.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temporary directory used to isolate Claude
        project state from the developer's real ``~/.claude`` tree.
    """
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", tmp_path / "projects")
    client = await _httpx_client_with_canned_response(
        _conversation_response_body(
            labels={"omnigent.wrapper": "claude-code-native-ui"},
            external_session_id="claude-uuid-abc",
        ),
        200,
    )
    async with client:
        args = await claude_native._resolve_cold_resume_args(client, "conv_abc")
    assert args == ("--resume", "claude-uuid-abc")


@pytest.mark.asyncio
async def test_resolve_cold_resume_args_declines_resume_when_no_history(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Empty Omnigent history → ``()`` (launch fresh), not ``("--resume", sid)``.

    An ``external_session_id`` is set, but the conversation has no
    convertible items, so the synthesized transcript would be empty.
    ``claude --resume`` against an empty transcript exits with "No
    conversation found" instead of starting; on the interactive CLI path
    that leaves the user with a dead launch. The helper must decline
    ``--resume`` and return ``()`` so the spawn launches a fresh claude,
    mirroring the runner-side guard in
    :func:`_ensure_local_claude_resume_transcript`.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temporary directory isolating Claude project state.
    """
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", tmp_path / "projects")
    client = await _httpx_client_with_canned_response(
        _conversation_response_body(
            labels={"omnigent.wrapper": "claude-code-native-ui"},
            external_session_id="claude-uuid-abc",
        ),
        200,
        items=[],
    )
    async with client:
        args = await claude_native._resolve_cold_resume_args(client, "conv_abc")
    assert args == ()
    # And it must not leave an empty transcript behind for a later launch.
    assert list((tmp_path / "projects").rglob("claude-uuid-abc.jsonl")) == []


@pytest.mark.asyncio
async def test_resolve_cold_resume_args_bootstraps_missing_local_claude_transcript(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Cross-machine cold resume downloads Omnigent history into Claude JSONL.

    This is the regression case behind the feature: the server knows
    the Omnigent conversation and Claude external session id, but the local
    machine has no ``~/.claude/projects/<cwd>/<sid>.jsonl``. The
    helper must fetch committed Omnigent items and write a transcript before
    returning ``--resume <sid>``; otherwise Claude starts with no
    local context.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    projects = tmp_path / "claude-projects"
    requested_paths: list[str] = []
    page_1_items = [
        {
            "id": "msg_user_1",
            "response_id": "resp_1",
            "type": "message",
            "status": "completed",
            "role": "user",
            "content": [{"type": "input_text", "text": "open TODO.md"}],
        },
        {
            "id": "fc_read_1",
            "response_id": "resp_1",
            "type": "function_call",
            "status": "completed",
            "model": "claude-native-ui",
            "name": "Read",
            "arguments": '{"file_path":"TODO.md"}',
            "call_id": "toolu_read_1",
        },
    ]
    page_2_items = [
        {
            "id": "fco_read_1",
            "response_id": "resp_1",
            "type": "function_call_output",
            "status": "completed",
            "call_id": "toolu_read_1",
            "output": "contents",
        },
        {
            "id": "msg_assistant_1",
            "response_id": "resp_1",
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "model": "claude-native-ui",
            "content": [{"type": "output_text", "text": "TODO.md says contents"}],
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Serve the session snapshot and two chronological item pages.

        :param request: Incoming mock HTTP request.
        :returns: Mock Omnigent response.
        """
        requested_paths.append(str(request.url))
        if request.url.path == "/v1/sessions/conv_abc":
            return httpx.Response(
                200,
                json=_conversation_response_body(
                    labels={"omnigent.wrapper": "claude-code-native-ui"},
                    external_session_id="claude-uuid-abc",
                ),
            )
        if request.url.path == "/v1/sessions/conv_abc/items":
            after = request.url.params.get("after")
            if after is None:
                return httpx.Response(
                    200,
                    json=_items_response_body(page_1_items, has_more=True, last_id="fc_read_1"),
                )
            assert after == "fc_read_1"
            return httpx.Response(200, json=_items_response_body(page_2_items))
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    monkeypatch.chdir(workspace)
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        args = await claude_native._resolve_cold_resume_args(client, "conv_abc")

    assert args == ("--resume", "claude-uuid-abc")
    transcript_path = (
        projects
        / claude_native._sanitize_claude_project_name(str(workspace.resolve()))
        / "claude-uuid-abc.jsonl"
    )
    assert transcript_path.is_file(), (
        f"expected synthesized Claude transcript at {transcript_path}, but it was not written"
    )
    records = [
        json.loads(line)
        for line in transcript_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [record["type"] for record in records] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert records[0]["message"] == {"role": "user", "content": "open TODO.md"}
    assert records[1]["message"]["content"] == [
        {
            "type": "tool_use",
            "id": "toolu_read_1",
            "name": "Read",
            "input": {"file_path": "TODO.md"},
        }
    ]
    assert records[2]["message"]["content"] == [
        {
            "type": "tool_result",
            "tool_use_id": "toolu_read_1",
            "content": "contents",
        }
    ]
    assert records[2]["parentUuid"] == records[1]["uuid"]
    assert records[3]["message"]["content"] == [{"type": "text", "text": "TODO.md says contents"}]
    # An item's wire "model" is the Omnigent agent name, not a Claude model
    # id. Writing it through makes `--resume` reject it ("Session model
    # claude-native-ui could not be restored") and silently fall back to a
    # different model, so no record may carry one.
    assert all("model" not in record["message"] for record in records), (
        f"agent name leaked into Claude's model slot: {records!r}"
    )
    assert all(record["sessionId"] == "claude-uuid-abc" for record in records)
    assert all(record["cwd"] == str(workspace.resolve()) for record in records)
    assert any("after=fc_read_1" in path for path in requested_paths), (
        f"history pagination was not followed; requests were {requested_paths!r}"
    )


@pytest.mark.asyncio
async def test_resolve_cold_resume_args_replaces_existing_local_claude_transcript(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Cold resume treats Omnigent history as source of truth over local JSONL.

    Claude can leave a local ``~/.claude/projects/<cwd>/<sid>.jsonl``
    that diverges from the Omnigent transcript we have persisted. The resume
    path must still fetch Omnigent items and overwrite that stale file before
    returning ``--resume <sid>``. If the helper reintroduces an early
    return when the local target exists, this test keeps the stale line
    and fails.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    projects = tmp_path / "claude-projects"
    transcript_path = (
        projects
        / claude_native._sanitize_claude_project_name(str(workspace.resolve()))
        / "claude-uuid-abc.jsonl"
    )
    transcript_path.parent.mkdir(mode=0o700, parents=True)
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": "claude-uuid-abc",
                "message": {"role": "user", "content": "stale local text"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    item_from_ap = {
        "id": "msg_user_fresh",
        "response_id": "resp_1",
        "type": "message",
        "status": "completed",
        "role": "user",
        "content": [{"type": "input_text", "text": "fresh Omnigent text"}],
    }
    item_requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Serve the session snapshot and AP-authoritative item page.

        :param request: Incoming mock HTTP request.
        :returns: Mock Omnigent response.
        """
        nonlocal item_requests
        if request.url.path == "/v1/sessions/conv_abc":
            return httpx.Response(
                200,
                json=_conversation_response_body(
                    labels={"omnigent.wrapper": "claude-code-native-ui"},
                    external_session_id="claude-uuid-abc",
                ),
            )
        if request.url.path == "/v1/sessions/conv_abc/items":
            item_requests += 1
            return httpx.Response(200, json=_items_response_body([item_from_ap]))
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    monkeypatch.chdir(workspace)
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        args = await claude_native._resolve_cold_resume_args(client, "conv_abc")

    assert args == ("--resume", "claude-uuid-abc")
    assert item_requests == 1, "cold resume must fetch Omnigent items even when local JSONL exists"
    records = [
        json.loads(line)
        for line in transcript_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [record["message"]["content"] for record in records] == ["fresh Omnigent text"]


_CLI_SIDE_CHAT_SESSION_ID = "5cdbea97a2fb0c659bc09605401e2bb2"


@pytest.mark.parametrize("is_side_chat", [True, False], ids=["side-chat", "main-chat"])
@pytest.mark.asyncio
async def test_resolve_cold_resume_args_fences_side_chat_history_on_the_cli_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    is_side_chat: bool,
) -> None:
    """
    A side chat resumed through the CLI gets the same reference-only boundary as the runner path.

    The copied parent item sits before the side question. The rebuilt transcript
    must place one hidden boundary record between them. A main chat gets none.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temporary directory isolating Claude project state.
    :param is_side_chat: Whether the conversation carries the side-chat label.
    """
    from omnigent.runtime.prompt import SIDE_REFERENCE_ONLY_INSTRUCTIONS
    from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    projects = tmp_path / "claude-projects"
    session_id = _CLI_SIDE_CHAT_SESSION_ID
    labels = {"omnigent.wrapper": "claude-code-native-ui"}
    if is_side_chat:
        labels[SIDE_CHAT_LABEL_KEY] = "1"
    history = [
        {
            "id": "5cdbea97a2fb0000",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Run the migration next."}],
        },
        {
            "id": "fb499e6b60525e56af49eff99a44dedf",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Side question"}],
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Serve the conversation snapshot and its item history.

        :param request: Incoming mock HTTP request.
        :returns: Mock Omnigent response.
        """
        if request.url.path == f"/v1/sessions/{session_id}":
            return httpx.Response(
                200,
                json=_conversation_response_body(
                    labels=labels,
                    external_session_id="claude-uuid-abc",
                ),
            )
        if request.url.path == f"/v1/sessions/{session_id}/items":
            return httpx.Response(200, json=_items_response_body(history))
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    monkeypatch.chdir(workspace)
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        args = await claude_native._resolve_cold_resume_args(client, session_id)

    assert args == ("--resume", "claude-uuid-abc")
    transcript_path = (
        projects
        / claude_native._sanitize_claude_project_name(str(workspace.resolve()))
        / "claude-uuid-abc.jsonl"
    )
    records = [
        json.loads(line)
        for line in transcript_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    expected = [
        ("Run the migration next.", False),
        *([(SIDE_REFERENCE_ONLY_INSTRUCTIONS, True)] if is_side_chat else []),
        ("Side question", False),
    ]
    assert [
        (record["message"]["content"], record.get("isMeta") is True) for record in records
    ] == expected
    assert [record["parentUuid"] for record in records] == [
        None,
        *(record["uuid"] for record in records[:-1]),
    ]


@pytest.mark.parametrize("resume_cost_usd", [1.25, None], ids=["cost", "no-cost"])
@pytest.mark.asyncio
async def test_ensure_local_claude_resume_transcript_restores_the_session_cost(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    resume_cost_usd: float | None,
) -> None:
    """
    The rebuilt transcript ends with the record Claude restores its cost from.

    ``claude --resume`` reads its running cost back only from a ``cost-state``
    record and skips a partial one. Without the record a cold-resumed session
    counts from zero, and its reports stay below the session's stored total,
    which only moves up. The bridge dir records the seeded cost for the
    forwarder's check, replacing an earlier launch's, and drops the previous
    process's statusLine snapshot, which would read as the new process's cost.
    """
    from omnigent.harnesses.claude_native import bridge as claude_bridge

    monkeypatch.setattr(claude_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    bridge_dir = claude_bridge.bridge_dir_for_conversation_id("conv_abc")
    claude_bridge.record_resume_cost_baseline(
        bridge_dir, claude_session_id="sid-earlier", cost_usd=0.5
    )
    snapshots = [bridge_dir / "context.json", bridge_dir / "context_raw.json"]
    for snapshot in snapshots:
        snapshot.write_text('{"total_cost_usd": 0.5}', encoding="utf-8")
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", tmp_path / "projects")
    client = await _httpx_client_with_canned_response(None, 200)
    async with client:
        written = await claude_native._ensure_local_claude_resume_transcript(
            client,
            session_id="conv_abc",
            external_session_id="sid123",
            workspace=tmp_path / "workspace",
            resume_cost_usd=resume_cost_usd,
        )

    assert written is not None
    records = [json.loads(line) for line in written.read_text(encoding="utf-8").splitlines()]
    cost_states = [record for record in records if record.get("type") == "cost-state"]
    if resume_cost_usd is None:
        assert cost_states == []
        assert claude_bridge.read_resume_cost_baseline(bridge_dir) is None
        assert all(snapshot.exists() for snapshot in snapshots)
        return
    assert claude_bridge.read_resume_cost_baseline(bridge_dir) == (
        claude_bridge.ResumeCostBaseline(claude_session_id="sid123", cost_usd=1.25)
    )
    assert not any(snapshot.exists() for snapshot in snapshots)
    assert cost_states == [records[-1]]
    assert set(records[-1]) == {
        "type",
        "sessionId",
        "totalCostUSD",
        "totalAPIDuration",
        "totalAPIDurationWithoutRetries",
        "totalToolDuration",
        "totalLinesAdded",
        "totalLinesRemoved",
        "totalDuration",
        "startTime",
        "hasUnknownModelCost",
        "modelUsage",
    }
    assert records[-1]["sessionId"] == "sid123"
    assert records[-1]["totalCostUSD"] == 1.25


@pytest.mark.asyncio
async def test_resolve_cold_resume_args_restores_the_session_cost(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A CLI cold resume carries the server's own-session cost into the transcript."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    projects = tmp_path / "projects"
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)
    snapshot = _conversation_response_body(
        labels={"omnigent.wrapper": "claude-code-native-ui"},
        external_session_id="claude-uuid-abc",
    )
    snapshot["native_usage_baseline"] = {"cumulative_cost_usd": 2.5}
    client = await _httpx_client_with_canned_response(snapshot, 200)
    async with client:
        args = await claude_native._resolve_cold_resume_args(client, "conv_abc")

    assert args == ("--resume", "claude-uuid-abc")
    transcript = (
        projects
        / claude_native._sanitize_claude_project_name(str(workspace.resolve()))
        / "claude-uuid-abc.jsonl"
    )
    last_record = json.loads(transcript.read_text(encoding="utf-8").splitlines()[-1])
    assert last_record["type"] == "cost-state"
    assert last_record["totalCostUSD"] == 2.5


@pytest.mark.parametrize(
    ("snapshot", "expected"),
    [
        ({"native_usage_baseline": {"cumulative_cost_usd": 2.5}}, 2.5),
        ({"native_usage_baseline": {"cumulative_cost_usd": 3}}, 3.0),
        ({"native_usage_baseline": {"cumulative_cost_usd": 0}}, None),
        ({"native_usage_baseline": {"cumulative_cost_usd": float("nan")}}, None),
        ({"native_usage_baseline": {"cumulative_cost_usd": float("inf")}}, None),
        ({"native_usage_baseline": {"cumulative_cost_usd": 10**400}}, None),
        ({"native_usage_baseline": {"cumulative_cost_usd": True}}, None),
        ({"native_usage_baseline": {"cumulative_cost_usd": "2.5"}}, None),
        ({"native_usage_baseline": {"cumulative_cost_usd": None}}, None),
        ({"native_usage_baseline": None}, None),
        ({}, None),
        (None, None),
    ],
    ids=[
        "float",
        "int",
        "zero",
        "nan",
        "inf",
        "overflow",
        "bool",
        "string",
        "null-cost",
        "null-baseline",
        "older-server",
        "not-a-dict",
    ],
)
def test_claude_resume_cost_from_snapshot_accepts_only_a_positive_cost(
    snapshot: object, expected: float | None
) -> None:
    """Only a positive, finite own-session cost is restored into Claude."""
    assert claude_native._claude_resume_cost_from_snapshot(snapshot) == expected


@pytest.mark.asyncio
async def test_resolve_cold_resume_args_resumes_a_copy_while_a_background_job_runs_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A session a background Claude job still runs resumes on a rebuilt copy.

    Claude refuses ``--resume`` for that session ("That session is running in
    the background"), and the job keeps appending to the original transcript,
    so the resume must leave that file alone and launch a copy under a new id.
    A later resume while the job still runs reuses that copy and rebuilds it.
    Both live in ``$CLAUDE_CONFIG_DIR/projects``, where that Claude reads them.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_dir = tmp_path / "claude-config"
    projects = config_dir / "projects"
    project_dir = projects / claude_native._sanitize_claude_project_name(str(workspace.resolve()))
    live_transcript = project_dir / "claude-uuid-abc.jsonl"
    project_dir.mkdir(mode=0o700, parents=True)
    live_line = json.dumps({"type": "user", "sessionId": "claude-uuid-abc"}) + "\n"
    live_transcript.write_text(live_line, encoding="utf-8")
    (config_dir / "sessions").mkdir(parents=True)
    (config_dir / "sessions" / f"{os.getppid()}.json").write_text(
        json.dumps({"sessionId": "claude-uuid-abc", "kind": "bg", "jobId": "ab12cd34"}),
        encoding="utf-8",
    )
    item_from_ap = {
        "id": "msg_user_1",
        "response_id": "resp_1",
        "type": "message",
        "status": "completed",
        "role": "user",
        "content": [{"type": "input_text", "text": "fresh Omnigent text"}],
    }
    items_from_ap = [item_from_ap]

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Serve the session snapshot and its item page.

        :param request: Incoming mock HTTP request.
        :returns: Mock Omnigent response.
        """
        if request.url.path == "/v1/sessions/conv_abc":
            return httpx.Response(
                200,
                json=_conversation_response_body(
                    labels={"omnigent.wrapper": "claude-code-native-ui"},
                    external_session_id="claude-uuid-abc",
                ),
            )
        if request.url.path == "/v1/sessions/conv_abc/items":
            return httpx.Response(200, json=_items_response_body(items_from_ap))
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    monkeypatch.chdir(workspace)
    # Claude keeps transcripts in its config dir, never in the home default.
    default_projects = tmp_path / "home-claude-projects"
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", default_projects)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        args = await claude_native._resolve_cold_resume_args(client, "conv_abc")
        items_from_ap.append(
            {
                **item_from_ap,
                "id": "msg_user_2",
                "response_id": "resp_2",
                "content": [{"type": "input_text", "text": "later Omnigent text"}],
            }
        )
        later_args = await claude_native._resolve_cold_resume_args(client, "conv_abc")

    assert args[0] == "--resume"
    copy_session_id = args[1]
    assert copy_session_id != "claude-uuid-abc"
    assert later_args == args
    assert live_transcript.read_text(encoding="utf-8") == live_line
    copy_transcript = project_dir / f"{copy_session_id}.jsonl"
    marker = copy_transcript.with_suffix(".omnigent-resume-copy")
    assert marker.is_file()
    assert not live_transcript.with_suffix(".omnigent-resume-copy").exists()
    records = [
        json.loads(line)
        for line in copy_transcript.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [record["message"]["content"] for record in records] == [
        "fresh Omnigent text",
        "later Omnigent text",
    ]
    assert {record["sessionId"] for record in records} == {copy_session_id}
    assert sorted(path.name for path in project_dir.iterdir()) == sorted(
        [live_transcript.name, copy_transcript.name, marker.name]
    )
    assert not default_projects.exists()


def test_resume_copy_id_is_fresh_while_a_live_claude_has_the_copy_open(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A stable copy another live Claude still has open is not rebuilt under it."""
    config_dir = tmp_path / "claude-config"
    sessions = config_dir / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    (sessions / f"{os.getppid()}.json").write_text(
        json.dumps({"sessionId": "claude-uuid-abc", "kind": "bg"}), encoding="utf-8"
    )
    stable_copy = claude_native._claude_resume_session_id("claude-uuid-abc", session_id="conv_abc")
    assert stable_copy != "claude-uuid-abc"
    assert claude_native._claude_resume_session_id("claude-uuid-abc", session_id="conv_abc") == (
        stable_copy
    )

    # The previous launch's Claude still runs on the copy, e.g. a CLI-attached pane.
    holder = subprocess.Popen(["sleep", "30"])
    try:
        (sessions / f"{holder.pid}.json").write_text(
            json.dumps({"sessionId": stable_copy, "kind": "interactive"}), encoding="utf-8"
        )
        fresh_copy = claude_native._claude_resume_session_id(
            "claude-uuid-abc", session_id="conv_abc"
        )
    finally:
        holder.kill()
        holder.wait()

    assert fresh_copy not in {stable_copy, "claude-uuid-abc"}


def test_resume_copy_id_is_distinct_while_an_interactive_pane_holds_the_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A pane that has the native id open, as a rewind's continuation does, keeps its file.

    Rewind leaves the source and the continuation on one native id. Resuming the source
    then has to rebuild into another id, and an id no live Claude holds resumes in place.
    """
    config_dir = tmp_path / "claude-config"
    sessions = config_dir / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    assert (
        claude_native._claude_resume_session_id("claude-uuid-abc", session_id="conv_abc")
        == "claude-uuid-abc"
    )
    pane = subprocess.Popen(["sleep", "30"])
    try:
        (sessions / f"{pane.pid}.json").write_text(
            json.dumps({"sessionId": "claude-uuid-abc", "kind": "interactive"}), encoding="utf-8"
        )
        resumed = claude_native._claude_resume_session_id("claude-uuid-abc", session_id="conv_abc")
    finally:
        pane.kill()
        pane.wait()

    assert resumed not in {"", "claude-uuid-abc"}
    assert (
        claude_native._claude_resume_session_id("claude-uuid-abc", session_id="conv_abc")
        == "claude-uuid-abc"
    )


@pytest.mark.asyncio
async def test_resolve_cold_resume_args_resumes_in_place_when_the_registry_check_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A registry probe that raises leaves the resume exactly as it was before the check."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    projects = tmp_path / "claude-projects"
    item_from_ap = {
        "id": "msg_user_1",
        "response_id": "resp_1",
        "type": "message",
        "status": "completed",
        "role": "user",
        "content": [{"type": "input_text", "text": "fresh Omnigent text"}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Serve the session snapshot and its item page.

        :param request: Incoming mock HTTP request.
        :returns: Mock Omnigent response.
        """
        if request.url.path == "/v1/sessions/conv_abc":
            return httpx.Response(
                200,
                json=_conversation_response_body(
                    labels={"omnigent.wrapper": "claude-code-native-ui"},
                    external_session_id="claude-uuid-abc",
                ),
            )
        if request.url.path == "/v1/sessions/conv_abc/items":
            return httpx.Response(200, json=_items_response_body([item_from_ap]))
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    def broken_registry(session_id: str, **kwargs: object) -> None:
        raise RuntimeError("unreadable registry")

    monkeypatch.chdir(workspace)
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)
    monkeypatch.setattr(claude_native, "find_background_holder", broken_registry)
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        args = await claude_native._resolve_cold_resume_args(client, "conv_abc")

    assert args == ("--resume", "claude-uuid-abc")


@pytest.mark.asyncio
async def test_resolve_cold_resume_args_keeps_a_held_transcript_when_history_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Unreachable history while a job holds the session fails, never resuming the original."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_dir = tmp_path / "claude-config"
    projects = config_dir / "projects"
    project_dir = projects / claude_native._sanitize_claude_project_name(str(workspace.resolve()))
    project_dir.mkdir(mode=0o700, parents=True)
    live_transcript = project_dir / "claude-uuid-abc.jsonl"
    live_line = json.dumps({"type": "user", "sessionId": "claude-uuid-abc"}) + "\n"
    live_transcript.write_text(live_line, encoding="utf-8")
    (config_dir / "sessions").mkdir(parents=True)
    (config_dir / "sessions" / f"{os.getppid()}.json").write_text(
        json.dumps({"sessionId": "claude-uuid-abc", "kind": "bg"}), encoding="utf-8"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Serve the session snapshot; every item page fails.

        :param request: Incoming mock HTTP request.
        :returns: Mock Omnigent response.
        """
        if request.url.path == "/v1/sessions/conv_abc":
            return httpx.Response(
                200,
                json=_conversation_response_body(
                    labels={"omnigent.wrapper": "claude-code-native-ui"},
                    external_session_id="claude-uuid-abc",
                ),
            )
        return httpx.Response(500, json={"error": {"code": "internal_error"}})

    monkeypatch.chdir(workspace)
    # Claude keeps transcripts in its config dir, never in the home default.
    default_projects = tmp_path / "home-claude-projects"
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", default_projects)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        with pytest.raises(click.ClickException):
            await claude_native._resolve_cold_resume_args(client, "conv_abc")

    assert live_transcript.read_text(encoding="utf-8") == live_line
    assert [path.name for path in project_dir.iterdir()] == [live_transcript.name]
    assert not default_projects.exists()


@pytest.mark.asyncio
async def test_ensure_local_claude_resume_transcript_repairs_stale_duplicated_image(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    An already-generated transcript with the old duplicate self-heals.

    Pre-fix rebuilds wrote an intact image's base64 twice — once in the
    rehydrated ``tool_result`` content block and again verbatim in
    ``toolUseResult``. The resume helper always rewrites the transcript
    from Omnigent items before launch (no cache, no migration), so a
    stale affected file is repaired on the next resume: after the
    rebuild the payload must appear exactly once.
    """
    # Padded so the fixture is already canonical standard base64.
    b64 = "iVBORw0KGgo" + "D" * 5000 + "="
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    projects = tmp_path / "claude-projects"
    transcript_path = (
        projects
        / claude_native._sanitize_claude_project_name(str(workspace.resolve()))
        / "claude-uuid-img.jsonl"
    )
    transcript_path.parent.mkdir(mode=0o700, parents=True)
    image_block = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": b64},
    }
    stale_record = {
        "type": "user",
        "sessionId": "claude-uuid-img",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": [image_block]}
            ],
        },
        "toolUseResult": json.dumps([image_block], separators=(",", ":")),
    }
    transcript_path.write_text(json.dumps(stale_record) + "\n", encoding="utf-8")
    assert transcript_path.read_text(encoding="utf-8").count(b64) == 2, "pre-fix wedged state"

    image_item = {
        "id": "fco_1",
        "response_id": "resp_1",
        "type": "function_call_output",
        "call_id": "toolu_1",
        "output": json.dumps([image_block], separators=(",", ":")),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve the AP-authoritative item page carrying the image output."""
        del request
        return httpx.Response(200, json=_items_response_body([image_item]))

    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects)
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        written = await claude_native._ensure_local_claude_resume_transcript(
            client,
            session_id="conv_abc",
            external_session_id="claude-uuid-img",
            workspace=workspace.resolve(),
        )

    assert written == transcript_path
    text = written.read_text(encoding="utf-8")
    assert text.count(b64) == 1, "rebuild must drop the duplicated toolUseResult base64"
    record = json.loads(text.splitlines()[0])
    content = record["message"]["content"][0]["content"]
    assert content[0]["source"]["data"] == b64, "the model-visible image must survive"
    assert b64 not in record["toolUseResult"]


@pytest.mark.asyncio
async def test_resolve_cold_resume_args_warns_when_external_session_id_missing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    Claude-native conv with no captured external_session_id (crashed
    before first hook, etc.) returns ``()`` and prints a warning.
    The Omnigent conv id still survives — the new terminal binds
    to the same row — but Claude starts fresh. Critical: this
    branch MUST NOT raise so the user can recover the conv even
    when the prior claude side is unrecoverable.
    """
    client = await _httpx_client_with_canned_response(
        _conversation_response_body(
            labels={"omnigent.wrapper": "claude-code-native-ui"},
            external_session_id=None,
        ),
        200,
    )
    async with client:
        args = await claude_native._resolve_cold_resume_args(client, "conv_abc")
    assert args == ()
    captured = capsys.readouterr()
    # Warning lands on stderr (click.echo(..., err=True) in production).
    assert "claude session id was never captured" in captured.err


@pytest.mark.asyncio
async def test_resolve_cold_resume_args_rejects_non_claude_native_conv() -> None:
    """
    A conv whose wrapper label is NOT claude-native is an
    ``omnigent claude --resume <run-conv-id>`` programmer error.
    Fail loud with a redirect hint rather than silently launching
    claude over a chat session whose state the wrapper doesn't
    own.
    """
    client = await _httpx_client_with_canned_response(
        _conversation_response_body(
            # Wrapper label absent → treated as "not claude-native".
            labels={},
            external_session_id=None,
        ),
        200,
    )
    async with client:
        with pytest.raises(click.ClickException) as excinfo:
            await claude_native._resolve_cold_resume_args(client, "conv_abc")
    assert "not a claude-native session" in excinfo.value.message
    # Redirect hint includes the right command and conv id so the
    # user can copy-paste to recover. If this assertion fails, the
    # error becomes a dead-end.
    assert "omnigent run --resume conv_abc" in excinfo.value.message


@pytest.mark.asyncio
async def test_resolve_cold_resume_args_raises_on_missing_conversation() -> None:
    """
    404 from the server is an unambiguous "no such conv" — surface
    a clear error so the user doesn't wait for a session that won't
    materialize. The error must include the conv id so the user can
    spot a typo.
    """
    client = await _httpx_client_with_canned_response(None, 404)
    async with client:
        with pytest.raises(click.ClickException) as excinfo:
            await claude_native._resolve_cold_resume_args(client, "conv_missing")
    assert "conv_missing" in excinfo.value.message
    assert "not found" in excinfo.value.message


@pytest.mark.asyncio
async def test_resolve_cold_resume_args_warning_lands_in_logger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Missing ``external_session_id`` warns via ``_logger.warning``.

    The ``click.echo`` channel covers the foreground user; the
    logger channel covers post-hoc debug (log aggregation /
    Sentry). Without the logger call, a remote / cron run would
    silently lose Claude-side context with no breadcrumb. This
    test enforces both channels stay wired.

    Patches ``_logger.warning`` directly rather than relying on
    caplog — caplog is sensitive to logger propagation state set
    up by other tests in the same session, which made earlier
    versions of this assertion order-dependent.
    """
    captured_warnings: list[str] = []
    monkeypatch.setattr(
        claude_native._logger,
        "warning",
        lambda message, *args, **kwargs: captured_warnings.append(
            message % args if args else message,
        ),
    )

    client = await _httpx_client_with_canned_response(
        _conversation_response_body(
            labels={"omnigent.wrapper": "claude-code-native-ui"},
            external_session_id=None,
        ),
        200,
    )
    async with client:
        result = await claude_native._resolve_cold_resume_args(client, "conv_abc")
    assert result == ()
    # Warning was issued — if a regression replaced
    # ``_logger.warning(...)`` with ``pass`` or a print, this
    # assertion catches it.
    assert any("conv_abc" in m for m in captured_warnings), (
        f"Expected a WARNING mentioning 'conv_abc'; got {captured_warnings!r}"
    )


# ── _prepare_claude_terminal cold-resume integration ─────────


@pytest.mark.asyncio
async def test_prepare_claude_terminal_cold_resume_injects_external_session_id(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Cold-resume threads ``--resume <claude_sid>`` into the args
    passed to ``_launch_claude_terminal``.

    Load-bearing assertion: the conv id stays the SAME Omnigent
    id end-to-end (no new id minted), AND the spawned terminal
    receives Claude's prior session id as the first two args. A
    regression that dropped the cold-resume args at the launch
    seam would silently lose Claude-side context — the user keeps
    the Omnigent conv id but Claude starts fresh. Tests
    ``_resolve_cold_resume_args`` in isolation cannot catch this.
    """
    captured_terminal_args: dict[str, Any] = {}

    async def _fake_find_running(_client: object, _session_id: str) -> str | None:
        """
        No live terminal → force the cold-resume code path.

        :param _client: Unused HTTP client.
        :param _session_id: Unused conversation id.
        :returns: ``None`` to indicate "no terminal alive".
        """
        return None

    async def _fake_resolve_cold_resume_args(
        _client: object,
        _session_id: str,
    ) -> tuple[str, ...]:
        """
        Stand in for the real wrapper-label / external_session_id
        lookup. Returns the args that production injects.

        :param _client: Unused HTTP client.
        :param _session_id: Unused conversation id.
        :returns: Fixed ``("--resume", "claude-sid-abc")``.
        """
        return ("--resume", "claude-sid-abc")

    async def _fake_fetch_labels(
        _client: object,
        _session_id: str,
    ) -> dict[str, str]:
        """
        Return no bridge label for this legacy cold-resume fixture.

        :param _client: Unused HTTP client.
        :param _session_id: Existing conversation id.
        :returns: Empty labels so the bridge id falls back to the
            session id.
        """
        return {}

    async def _fake_bind_session_runner(*args: object, **kwargs: object) -> None:
        """No-op bind to keep the integration test focused on args."""
        del args, kwargs

    async def _fake_launch_claude_terminal(
        _client: object,
        session_id: str,
        claude_args: tuple[str, ...],
        *,
        command: str,
        bridge_dir: Path,
        claude_config: claude_native.ClaudeNativeUcodeConfig | None = None,
        append_system_prompt: str | None = None,
        allowed_tools: tuple[str, ...] = (),
    ) -> str:
        """
        Capture the launch args without invoking the real runner.

        :param _client: HTTP client (ignored).
        :param session_id: Omnigent conversation id — captured
            for the end-to-end assertion.
        :param claude_args: Args the launch will pass to claude —
            this is the load-bearing capture.
        :param command: Executable name (ignored).
        :param bridge_dir: Bridge directory (ignored).
        :param claude_config: Optional ucode config (ignored).
        :returns: A fixed terminal id.
        """
        captured_terminal_args["session_id"] = session_id
        captured_terminal_args["claude_args"] = claude_args
        captured_terminal_args["append_system_prompt"] = append_system_prompt
        captured_terminal_args["allowed_tools"] = allowed_tools
        del command, bridge_dir, claude_config
        return "terminal_claude_main"

    monkeypatch.setattr(
        claude_native,
        "_find_running_claude_terminal",
        _fake_find_running,
    )
    monkeypatch.setattr(
        claude_native,
        "_resolve_cold_resume_args",
        _fake_resolve_cold_resume_args,
    )
    monkeypatch.setattr(
        claude_native,
        "_fetch_claude_session_labels",
        _fake_fetch_labels,
    )
    monkeypatch.setattr(
        claude_native,
        "_bind_session_runner",
        _fake_bind_session_runner,
    )
    monkeypatch.setattr(
        claude_native,
        "_launch_claude_terminal",
        _fake_launch_claude_terminal,
    )
    monkeypatch.setattr(
        claude_native,
        "prepare_bridge_dir",
        lambda session_id, *, bridge_id=None, workspace, **_vocabulary: (
            tmp_path / (bridge_id or session_id)
        ),
    )
    monkeypatch.setattr(
        claude_native,
        "reset_transcript_forward_state",
        lambda bridge_dir: None,
    )

    async with httpx.AsyncClient(base_url="http://test") as http_client:
        prepared = await claude_native._prepare_claude_terminal(
            base_url="http://test",
            headers={},
            session_id="conv_abc",
            runner_id="runner_xyz",
            session_bundle=None,
            claude_args=("--print", "hello"),
            command="claude",
            append_system_prompt="Wrapper bridge instructions.",
        )
        del http_client  # context-managed by the with block

    # Omnigent conv id survives end-to-end. If this assertion
    # fails, the wrapper minted a new session id on cold resume —
    # exactly what the user told us NOT to do.
    assert prepared.session_id == "conv_abc"
    assert captured_terminal_args["session_id"] == "conv_abc"
    # Cold-resume args land at the FRONT of claude's argv, with the
    # user's passthrough args after. A regression that appended
    # them OR dropped them would fail this assertion.
    assert captured_terminal_args["claude_args"] == (
        "--resume",
        "claude-sid-abc",
        "--print",
        "hello",
    )
    # Cold resume launches a new terminal (no early reattach return), so raw
    # author instructions must reach --append-system-prompt exactly as given.
    assert captured_terminal_args["append_system_prompt"] == "Wrapper bridge instructions."
    assert captured_terminal_args["allowed_tools"] == ()

    # Load-bearing for the duplicate-message bug: cold resume
    # MUST set ``cold_resumed=True`` so the transcript forwarder seeks
    # to the current transcript end on first read. Without this,
    # ``--resume <claude_sid>`` makes Claude reopen the prior JSONL
    # transcript, the forwarder reads it from offset 0, and every
    # prior turn is POSTed back to AP. There is no server-side dedup
    # to collapse those re-posts, so seeking to the end is the only
    # thing preventing duplicate turns. ``reattached`` stays ``False``
    # because we launched a new terminal — the wrapper still owns
    # teardown, unlike the hot-reattach case.
    assert prepared.cold_resumed is True, (
        "cold resume must set cold_resumed=True; without it the "
        "forwarder reads the prior transcript from offset 0 and "
        "re-broadcasts every prior turn on resume."
    )
    assert prepared.reattached is False, (
        "cold resume launches a new terminal; reattached must be False "
        "so the wrapper still closes the terminal on exit."
    )


@pytest.mark.asyncio
async def test_prepare_claude_terminal_fresh_session_is_not_cold_resumed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Fresh sessions (no ``session_id``) must not be marked ``cold_resumed``.

    Counter-test for the cold-resume regression: a brand-new session
    has no prior transcript to skip, so the forwarder should read
    from offset 0 and surface every item as it arrives. Marking it
    ``cold_resumed=True`` would silently swallow the first turn’s
    transcript on a fresh launch — the user would type a prompt
    and see no assistant reply mirrored to the web UI.
    """

    async def _fake_create_session(
        _client: object,
        _bundle: bytes,
        *,
        bridge_id: str,
        claude_args: tuple[str, ...] = (),
    ) -> str:
        """Return a freshly-minted conv id without HTTP."""
        del _client, _bundle, bridge_id
        assert claude_args == ("--effort", "xhigh")
        return "conv_new"

    async def _fake_bind_session_runner(*args: object, **kwargs: object) -> None:
        """No-op bind to keep the test focused on the flag."""
        del args, kwargs

    async def _fake_launch_claude_terminal(
        _client: object,
        _session_id: str,
        _claude_args: tuple[str, ...],
        *,
        command: str,
        bridge_dir: Path,
        claude_config: claude_native.ClaudeNativeUcodeConfig | None = None,
        append_system_prompt: str | None = None,
        allowed_tools: tuple[str, ...] = (),
    ) -> str:
        """Return a fixed terminal id without spawning anything."""
        assert append_system_prompt == "Fresh session bridge instructions."
        assert allowed_tools == ()
        del _client, _session_id, _claude_args, command, bridge_dir, claude_config
        return "terminal_claude_main"

    monkeypatch.setattr(claude_native, "_create_claude_session", _fake_create_session)
    monkeypatch.setattr(claude_native, "_bind_session_runner", _fake_bind_session_runner)
    monkeypatch.setattr(claude_native, "_launch_claude_terminal", _fake_launch_claude_terminal)
    monkeypatch.setattr(
        claude_native,
        "prepare_bridge_dir",
        lambda session_id, *, bridge_id=None, workspace, **_vocabulary: (
            tmp_path / (bridge_id or session_id)
        ),
    )
    monkeypatch.setattr(
        claude_native,
        "reset_transcript_forward_state",
        lambda bridge_dir: None,
    )

    async with httpx.AsyncClient(base_url="http://test") as http_client:
        prepared = await claude_native._prepare_claude_terminal(
            base_url="http://test",
            headers={},
            session_id=None,
            runner_id="runner_xyz",
            session_bundle=b"fake-bundle",
            claude_args=("--effort", "xhigh"),
            command="claude",
            append_system_prompt="Fresh session bridge instructions.",
        )
        del http_client

    # Both flags must be False on a fresh session. ``cold_resumed=True``
    # here would mean the forwarder skips to the end of the (empty)
    # transcript on first read — fine for empty files, but if the
    # check ever changes to ``cold_resumed or reattached`` AND the
    # transcript has any pre-existing content (e.g. a system header
    # claude writes on cold start), the first turn would be dropped.
    assert prepared.cold_resumed is False
    assert prepared.reattached is False


def test_wrapper_spec_startup_instructions_resolves_prompt(tmp_path: Path) -> None:
    """The ``omnigent claude`` wrapper's own materialized spec is resolvable.

    Its ``prompt`` field is real ``AgentSpec.instructions`` content (the
    bridge-behavior description), not framework-composed text, so it must
    reach ``--append-system-prompt`` like any other claude-native author
    instructions.
    """
    spec_path = claude_native._materialize_claude_agent_spec(tmp_path)
    result = claude_native._wrapper_spec_startup_instructions(spec_path)
    assert result is not None
    assert "Claude Code is running in the session terminal" in result
    assert result.endswith(WORKSPACE_IMAGE_INSTRUCTION)


def test_wrapper_spec_startup_instructions_degrades_on_malformed_spec(tmp_path: Path) -> None:
    """A malformed wrapper spec must not block the terminal launch."""
    bad_spec = tmp_path / "bad.yaml"
    bad_spec.write_text("not: [valid, agent, spec")
    assert (
        claude_native._wrapper_spec_startup_instructions(bad_spec) == WORKSPACE_IMAGE_INSTRUCTION
    )


@pytest.mark.asyncio
async def test_attach_passes_start_at_end_true_on_cold_resume(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    ``cold_resumed=True`` propagates to ``supervise_forwarder`` as
    ``start_at_end=True``.

    This is the load-bearing assertion that ties the
    ``PreparedClaudeTerminal.cold_resumed`` flag to the actual
    transcript-forwarder behavior. Without ``start_at_end=True``,
    the forwarder seeds ``byte_offset=0`` for a fresh cursor and
    re-reads every transcript record that ``claude --resume``
    reopened. If a future refactor changed ``_attach_with_transcript_forwarder``
    to pass ``prepared.reattached`` again (the original buggy
    behavior), this test would fail: cold resume's ``reattached``
    is ``False`` by construction, so the forwarder would still
    walk the prior transcript from offset 0 and Omnigent would broadcast
    every prior turn as new.
    """
    captured: dict[str, Any] = {}
    forwarder_started = asyncio.Event()

    async def fake_attach(attach_url: str, *, headers: dict[str, str]) -> bool:
        """
        Wait for the forwarder to start, then exit.

        Without the wait, ``create_task(supervise_forwarder(...))``
        is scheduled but never gets a chance to run before the
        finally block cancels it, and ``captured`` stays empty.
        Awaiting the event yields to the loop so ``fake_forward``
        runs its first line.
        """
        del attach_url, headers
        await forwarder_started.wait()
        return True

    async def fake_forward(**kwargs: object) -> None:
        """Capture forwarder kwargs without doing any HTTP work."""
        captured.update(kwargs)
        forwarder_started.set()
        # Block so the create_task wrapper can cancel us in cleanup.
        await asyncio.sleep(3600)

    async def fake_close(**kwargs: object) -> None:
        """No-op terminal close — cold resume owns its terminal."""
        del kwargs

    monkeypatch.setattr(claude_native, "_close_claude_terminal", fake_close)
    monkeypatch.setattr(claude_native, "supervise_forwarder", fake_forward)

    prepared = claude_native.PreparedClaudeTerminal(
        session_id="conv_abc",
        terminal_id=claude_native.claude_terminal_resource_id(),
        bridge_dir=tmp_path / "bridge",
        reattached=False,
        cold_resumed=True,
    )
    await claude_native._attach_with_transcript_forwarder(
        base_url="https://example.com",
        headers={},
        prepared=prepared,
        agent_name=claude_native._AGENT_NAME,
        attach_url="wss://example.com/attach",
        attach=fake_attach,
    )

    # The supervisor MUST have been started with start_at_end=True.
    # A regression that wired ``start_at_end=prepared.reattached``
    # (the original buggy code) would land False here — cold resume
    # has reattached=False — and the forwarder would replay the
    # prior transcript on first poll. ``True`` confirms the OR-of-
    # flags fix in ``_attach_with_transcript_forwarder``.
    assert captured.get("start_at_end") is True, (
        f"cold_resumed=True must force start_at_end=True; got "
        f"start_at_end={captured.get('start_at_end')!r}. Without this, "
        f"every prior turn in the reopened claude transcript is "
        f"re-POSTed to Omnigent on resume and broadcast to live clients."
    )


@pytest.mark.asyncio
async def test_attach_passes_start_at_end_false_on_fresh_launch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Fresh launches (neither reattached nor cold-resumed) keep
    ``start_at_end=False``.

    Counter-test bracketing the OR fix: if the wrapper ever
    short-circuited to ``start_at_end=True`` unconditionally, the
    first turn of a brand-new session would be silently skipped —
    the forwarder would seek past whatever claude writes during
    its startup (system banner, ``SessionStart`` echo) and miss the
    user’s first message if it landed before the first poll.
    """
    captured: dict[str, Any] = {}
    forwarder_started = asyncio.Event()

    async def fake_attach(attach_url: str, *, headers: dict[str, str]) -> bool:
        """
        Wait for the forwarder to record kwargs, then exit.

        See the cold-resume counterpart for why we have to yield
        here — a synchronous return would cancel the forwarder
        task before its body runs.
        """
        del attach_url, headers
        await forwarder_started.wait()
        return True

    async def fake_forward(**kwargs: object) -> None:
        """Capture forwarder kwargs without doing any HTTP work."""
        captured.update(kwargs)
        forwarder_started.set()
        await asyncio.sleep(3600)

    async def fake_close(**kwargs: object) -> None:
        """No-op terminal close."""
        del kwargs

    monkeypatch.setattr(claude_native, "_close_claude_terminal", fake_close)
    monkeypatch.setattr(claude_native, "supervise_forwarder", fake_forward)

    prepared = claude_native.PreparedClaudeTerminal(
        session_id="conv_new",
        terminal_id=claude_native.claude_terminal_resource_id(),
        bridge_dir=tmp_path / "bridge",
        reattached=False,
        cold_resumed=False,
    )
    await claude_native._attach_with_transcript_forwarder(
        base_url="https://example.com",
        headers={},
        prepared=prepared,
        agent_name=claude_native._AGENT_NAME,
        attach_url="wss://example.com/attach",
        attach=fake_attach,
    )

    assert captured.get("start_at_end") is False, (
        f"fresh launch must keep start_at_end=False so the first "
        f"transcript items are forwarded; got "
        f"start_at_end={captured.get('start_at_end')!r}."
    )


# ── _is_claude_native_conversation (chat-side redirect helper) ─


def test_is_claude_native_conversation_returns_true_on_matching_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    200 + ``omnigent.wrapper=claude-code-native-ui`` → True.

    This is the load-bearing decision for the chat-redirect path
    (``_chat_with_server`` calls this to decide whether to redirect
    a resume into the claude wrapper). A False negative here is
    exactly the resume misroute.
    """
    from omnigent import chat

    def _fake_get(url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        """Canned 200 response with the claude-native wrapper label."""
        del url, headers, timeout
        return httpx.Response(
            200,
            json={
                "labels": {"omnigent.wrapper": "claude-code-native-ui"},
            },
        )

    monkeypatch.setattr(chat.httpx, "get", _fake_get)
    monkeypatch.setattr(chat, "_remote_headers", lambda server_url=None, **_kw: {})

    assert (
        chat._is_claude_native_conversation(
            base_url="http://test",
            conversation_id="conv_abc",
        )
        is True
    )


@pytest.mark.parametrize(
    "labels",
    [
        {},
        {"omnigent.wrapper": "some-other-wrapper"},
        {"unrelated": "x"},
    ],
)
def test_is_claude_native_conversation_returns_false_on_non_matching_label(
    monkeypatch: pytest.MonkeyPatch,
    labels: dict[str, str],
) -> None:
    """
    Non-claude wrapper / missing label / unrelated label → False.

    The chat REPL stays on its normal AP-REPL path for these
    conversations.
    """
    from omnigent import chat

    def _fake_get(_url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        """Canned 200 response with the parametrized labels."""
        del headers, timeout
        return httpx.Response(200, json={"labels": labels})

    monkeypatch.setattr(chat.httpx, "get", _fake_get)
    monkeypatch.setattr(chat, "_remote_headers", lambda server_url=None, **_kw: {})

    assert (
        chat._is_claude_native_conversation(
            base_url="http://test",
            conversation_id="conv_abc",
        )
        is False
    )


@pytest.mark.parametrize("status_code", [401, 403, 404, 500])
def test_is_claude_native_conversation_logs_warning_on_non_200(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    """
    Non-200 returns False but ALSO logs a warning. Without the
    warning a misrouted resume (auth failure → silent Omnigent REPL on
    top of a tmux session) would have zero breadcrumbs in logs.

    Patches ``logger.warning`` directly (not caplog) to keep the
    assertion deterministic in the cross-file pytest sweep — caplog
    requires the right handler / propagation, which other tests'
    logging setup can disturb.
    """
    from omnigent import chat

    def _fake_get(_url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        """Canned error response at the parametrized status code."""
        del headers, timeout
        return httpx.Response(status_code)

    captured_warnings: list[str] = []
    monkeypatch.setattr(chat.httpx, "get", _fake_get)
    monkeypatch.setattr(chat, "_remote_headers", lambda server_url=None, **_kw: {})
    monkeypatch.setattr(
        chat.logger,
        "warning",
        lambda message, *args, **kwargs: captured_warnings.append(
            message % args if args else message,
        ),
    )

    result = chat._is_claude_native_conversation(
        base_url="http://test",
        conversation_id="conv_abc",
    )
    assert result is False
    # Status code appears in the log so the operator can act on
    # 401/403 (auth) vs 5xx (server flake) without guessing.
    assert any(str(status_code) in m and "conv_abc" in m for m in captured_warnings), (
        f"Expected a WARNING mentioning status {status_code} and conv_abc; "
        f"got {captured_warnings!r}"
    )


def test_is_claude_native_conversation_returns_false_on_transport_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Connection / DNS / TLS failure → False, with a warning logged.

    The caller falls back to the Omnigent REPL path, which surfaces its
    own connect-fail error; we just record what we saw so a flaky
    server doesn't cause a silent misroute.
    """
    from omnigent import chat

    def _raises(*_args: object, **_kwargs: object) -> httpx.Response:
        """Pretend the connect fails."""
        raise httpx.ConnectError("connection refused")

    captured_warnings: list[str] = []
    monkeypatch.setattr(chat.httpx, "get", _raises)
    monkeypatch.setattr(chat, "_remote_headers", lambda server_url=None, **_kw: {})
    monkeypatch.setattr(
        chat.logger,
        "warning",
        lambda message, *args, **kwargs: captured_warnings.append(
            message % args if args else message,
        ),
    )

    result = chat._is_claude_native_conversation(
        base_url="http://test",
        conversation_id="conv_abc",
    )
    assert result is False
    assert any("conv_abc" in m for m in captured_warnings), (
        f"Expected WARNING for transport error; got {captured_warnings!r}"
    )


# ── _align_working_directory_with_session (resume-time workspace prompt) ──
#
# These tests drive ``_align_working_directory_with_session``
# directly. The state module's roundtrip / persistence is covered
# in ``tests/harnesses/claude_native/test_claude_native_state.py``; here we exercise the
# decision-table behavior: matching cwd → no-op, mismatched +
# switch → chdir, mismatched + move → transcript move,
# mismatched + missing path → ClickException, legacy session →
# silent skip.
#
# Each test writes the launch state for a specific conv id via the
# real state module, then drives the helper. The autouse
# ``_isolate_claude_native_state`` fixture in ``tests/conftest.py``
# redirects the state root to a per-test tmp dir so writes never
# touch the developer's real ``~/.omnigent/``.


@dataclass(frozen=True)
class _WorkspaceActionTtyResult:
    """
    Result from a pseudo-terminal workspace action picker run.

    :param selected: Selected action, e.g. ``"move"``.
    :param rendered: Captured prompt-toolkit render output.
    """

    selected: str
    rendered: str


def _pick_workspace_action_with_tty_input(
    options: list[claude_native._ResumeWorkspaceActionOption],
    input_chunks: list[bytes],
    *,
    recorded_path: Path,
    current: Path,
) -> _WorkspaceActionTtyResult:
    """
    Run the workspace action picker against a real pseudo-terminal.

    :param options: Selectable action options.
    :param input_chunks: Raw keypress chunks, e.g. ``[b"\\x1b[B", b"\\r"]``.
    :param recorded_path: Recorded launch cwd rendered in the selector.
    :param current: Current cwd rendered in the selector.
    :returns: Selected action plus captured output.
    """
    result_queue: queue.Queue[str | BaseException] = queue.Queue()
    master_fd, slave_fd = os.openpty()
    slave_check_fd = os.dup(slave_fd)
    out = io.StringIO()

    def run_picker() -> None:
        """
        Run the prompt-toolkit picker on the slave TTY.

        :returns: None.
        """
        with os.fdopen(slave_fd, "r", encoding="utf-8", buffering=1) as slave:
            try:
                selected = claude_native._pick_resume_workspace_action_prompt_toolkit(
                    options,
                    recorded_path=recorded_path,
                    current=current,
                    out=out,
                    in_=slave,
                )
            except BaseException as exc:
                result_queue.put(exc)
            else:
                result_queue.put(selected)

    thread = threading.Thread(target=run_picker, daemon=True)
    thread.start()
    try:
        for index, chunk in enumerate(input_chunks):
            _wait_for_workspace_action_terminal_mode(slave_check_fd, thread, result_queue)
            rendered_len = len(out.getvalue())
            os.write(master_fd, chunk)
            if index < len(input_chunks) - 1:
                _wait_for_workspace_action_redraw(out, rendered_len)
        # Esc alone waits out prompt-toolkit's 0.5s escape-sequence timeout.
        thread.join(timeout=budget(5))
        if thread.is_alive():
            pytest.fail(f"workspace action picker hung; output={out.getvalue()!r}")
        payload = result_queue.get_nowait()
        if isinstance(payload, BaseException):
            raise payload
        return _WorkspaceActionTtyResult(selected=payload, rendered=out.getvalue())
    finally:
        for fd in (master_fd, slave_check_fd):
            with contextlib.suppress(OSError):
                os.close(fd)


def _wait_for_workspace_action_terminal_mode(
    slave_check_fd: int,
    thread: threading.Thread,
    result_queue: queue.Queue[str | BaseException],
) -> None:
    """
    Wait until prompt-toolkit has put the TTY in raw-ish mode.

    :param slave_check_fd: Duplicate slave pty file descriptor.
    :param thread: Thread running the picker.
    :param result_queue: Queue the picker thread reports its outcome to.
    :returns: None.
    """
    import termios
    import time

    deadline = time.monotonic() + budget(5)
    while True:
        # Look once more after a runner stall before honoring the deadline.
        if not termios.tcgetattr(slave_check_fd)[3] & termios.ICANON:
            return
        if not thread.is_alive():
            with contextlib.suppress(queue.Empty):
                payload = result_queue.get_nowait()
                if isinstance(payload, BaseException):
                    raise payload
                pytest.fail(f"workspace action picker returned {payload!r} before reading input")
        if time.monotonic() >= deadline:
            pytest.fail("workspace action picker did not enter terminal input mode")
        time.sleep(0.001)


def _wait_for_workspace_action_redraw(out: io.StringIO, previous_len: int) -> None:
    """
    Wait until the prompt-toolkit selector redraws after a keypress.

    prompt-toolkit repaints only changed lines, so any new output marks the
    redraw; the footer is not necessarily rewritten.

    :param out: Captured prompt-toolkit output stream.
    :param previous_len: Length of the captured output before the keypress.
    :returns: None.
    """
    import time

    deadline = time.monotonic() + budget(5)
    while len(out.getvalue()) <= previous_len:
        if time.monotonic() >= deadline:
            pytest.fail(f"workspace action picker did not redraw; output={out.getvalue()!r}")
        time.sleep(0.005)


def test_align_working_directory_no_state_silent_skip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Legacy session (no recorded state) → silent no-op.

    Sessions created before this tracking landed, or sessions
    created on a different machine, have no client-side state for
    this conv id. The helper must not prompt (we have no recorded
    cwd to compare against) and must not raise (the user might
    still be in the right directory). The wrapper proceeds; Claude
    surfaces its own error if the cwd actually mismatched.
    """
    monkeypatch.chdir(tmp_path)
    starting_cwd = Path.cwd().resolve()

    def fake_prompt(*args: object, **kwargs: object) -> str:
        raise AssertionError(
            f"click.prompt must not fire for a session with no recorded "
            f"state; args={args!r} kwargs={kwargs!r}"
        )

    monkeypatch.setattr(claude_native.click, "prompt", fake_prompt)

    # Must not raise even though the conv has no state on disk.
    claude_native._align_working_directory_with_session("conv_no_state")

    assert Path.cwd().resolve() == starting_cwd


def test_align_working_directory_matching_cwd_silent_skip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Recorded cwd matches current cwd → silent no-op.

    Verifies the path equality check uses ``Path.resolve()`` so a
    symlink-equivalent path matches the recorded canonical form.
    If this regresses to a string compare, every session opened
    via a symlinked directory (e.g. ``/repo`` vs
    ``/home/me/repo``) would prompt to chdir on every resume,
    which is noise the user has to dismiss every time.
    """
    from omnigent.harnesses.claude_native.state import write_launch_state

    monkeypatch.chdir(tmp_path)
    starting_cwd = Path.cwd().resolve()
    write_launch_state("conv_match", str(starting_cwd))

    def fake_prompt(*args: object, **kwargs: object) -> str:
        raise AssertionError(
            f"click.prompt must NOT be called when cwd matches; args={args!r} kwargs={kwargs!r}"
        )

    monkeypatch.setattr(claude_native.click, "prompt", fake_prompt)

    claude_native._align_working_directory_with_session("conv_match")

    assert Path.cwd().resolve() == starting_cwd, (
        f"cwd must not change when recorded path matches; "
        f"started at {starting_cwd}, now at {Path.cwd().resolve()}"
    )


def test_align_working_directory_switch_action_chdirs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Mismatched cwd, recorded path exists, user chooses switch → chdir.

    This is the happy-path fix for the bug the user reported:
    ``omnigent claude --resume`` invoked from a different
    directory than the session was started in must offer to
    switch, and on switch must actually mutate the process cwd so
    subsequent ``Path.cwd()`` reads in the launch flow see the
    new value. If chdir is missing or points elsewhere, Claude
    will still exit on launch.
    """
    from omnigent.harnesses.claude_native.state import write_launch_state

    recorded = tmp_path / "recorded-ws"
    recorded.mkdir()
    current = tmp_path / "current-ws"
    current.mkdir()
    monkeypatch.chdir(current)
    write_launch_state("conv_mismatch_switch", str(recorded.resolve()))

    prompt_calls: list[dict[str, object]] = []

    def fake_prompt(
        prompt: str,
        *,
        type: click.Choice,
        default: str,
        show_choices: bool,
        err: bool,
    ) -> str:
        """Capture the call and choose the switch action."""
        prompt_calls.append(
            {
                "prompt": prompt,
                "choices": tuple(type.choices),
                "default": default,
                "show_choices": show_choices,
                "err": err,
            }
        )
        return "switch"

    monkeypatch.setattr(claude_native.click, "prompt", fake_prompt)

    claude_native._align_working_directory_with_session("conv_mismatch_switch")

    # Side-effect: cwd actually moved. If chdir is missing the
    # picker UX is misleading — the user agrees to switch but
    # Claude still fails to resume because the wrapper never
    # acted on the answer.
    assert Path.cwd().resolve() == recorded.resolve(), (
        f"chdir on switch did not land; cwd is {Path.cwd().resolve()}, "
        f"expected {recorded.resolve()}."
    )
    # Action prompt fired exactly once. 0 = no prompt was shown
    # (silent chdir, bad UX); 2+ = duplicate prompt loop bug.
    assert len(prompt_calls) == 1, (
        f"expected exactly one prompt() call; got {len(prompt_calls)}: {prompt_calls!r}"
    )
    # ``switch`` stays the default when the original cwd exists:
    # pressing Enter should take the path Claude is known to accept.
    assert prompt_calls[0]["default"] == "switch", (
        f"workspace prompt default must be switch; got {prompt_calls[0]['default']!r}"
    )
    assert prompt_calls[0]["choices"] == ("switch", "leave"), (
        f"unexpected action choices without move; got {prompt_calls[0]['choices']!r}"
    )


def test_resume_workspace_action_tty_down_enter_selects_move(tmp_path: Path) -> None:
    """
    Down then Enter selects the highlighted ``move`` action.

    This exercises the real prompt-toolkit selector users see in a
    terminal. It fails if the workspace action prompt regresses to a
    typed-only Click prompt, if Down does not move the highlight, or
    if Enter does not select the highlighted action.
    """
    recorded = tmp_path / "old"
    recorded.mkdir()
    current = tmp_path / "new"
    current.mkdir()
    options = claude_native._resume_workspace_action_options(
        recorded_path=recorded.resolve(),
        current=current.resolve(),
        redirect_available=True,
    )

    result = _pick_workspace_action_with_tty_input(
        options,
        [b"\x1b[B", b"\r"],
        recorded_path=recorded.resolve(),
        current=current.resolve(),
    )

    assert result.selected == "move"
    action_lines = [
        line
        for line in result.rendered.splitlines()
        if "Switch working directory to" in line
        or "Move conversation to" in line
        or line.strip() == "Leave"
    ][-3:]
    assert len(action_lines) == 3
    assert not action_lines[0].lstrip().startswith(">")
    assert action_lines[1].lstrip().startswith(">"), (
        f"Down should highlight the move action. Output:\n{result.rendered!r}"
    )


def test_resume_workspace_action_tty_escape_leaves(tmp_path: Path) -> None:
    """
    Esc selects ``leave`` from the interactive workspace action prompt.

    The action prompt is a pre-launch safety gate, so Esc should not
    fall through into a known Claude crash. It maps to the explicit
    leave action that the caller turns into ``Resume cancelled``.
    """
    recorded = tmp_path / "old"
    recorded.mkdir()
    current = tmp_path / "new"
    current.mkdir()
    options = claude_native._resume_workspace_action_options(
        recorded_path=recorded.resolve(),
        current=current.resolve(),
        redirect_available=True,
    )

    result = _pick_workspace_action_with_tty_input(
        options,
        [b"\x1b"],
        recorded_path=recorded.resolve(),
        current=current.resolve(),
    )

    assert result.selected == "leave"


def test_resume_workspace_action_style_matches_shared_picker_theme() -> None:
    """
    Workspace action highlight colors match other terminal pickers.

    The resume conversation picker and this cwd-mismatch selector
    should feel like one UI surface. This catches regressions back to
    ad-hoc colors such as cyan for one selector and green for another.
    """
    style = claude_native._resume_workspace_action_style()

    selected = style.get_attrs_for_style_str("class:selected")
    accent = style.get_attrs_for_style_str(f"{PICKER_ACCENT} bold")
    muted = style.get_attrs_for_style_str(PICKER_MUTED)

    assert selected == accent
    assert style.get_attrs_for_style_str("class:accent-bold") == accent
    assert style.get_attrs_for_style_str("class:muted") == muted


def test_fetch_external_session_id_for_redirect_uses_session_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Redirect preflight fetches the session endpoint and returns the
    captured Claude session id.

    This catches regressions where the helper references the wrong
    URL-encoding function and silently falls back to no redirect,
    which removes the ``move`` action from the resume picker.
    """
    calls: list[dict[str, object]] = []

    class _FakeHttpxClient:
        """
        Minimal context-manager stand-in for :class:`httpx.Client`.

        :param base_url: Omnigent server base URL.
        :param headers: HTTP headers passed by the wrapper.
        :param timeout: Request timeout in seconds.
        :param trust_env: Whether env proxy settings are honored.
        """

        def __init__(
            self,
            *,
            base_url: str,
            headers: dict[str, str],
            timeout: float,
            trust_env: bool,
        ) -> None:
            """
            Capture construction arguments for later assertions.

            :param base_url: Omnigent server base URL.
            :param headers: HTTP headers passed by the wrapper.
            :param timeout: Request timeout in seconds.
            :param trust_env: Whether env proxy settings are honored.
            :returns: None.
            """
            calls.append(
                {
                    "base_url": base_url,
                    "headers": headers,
                    "timeout": timeout,
                    "trust_env": trust_env,
                }
            )

        def __enter__(self) -> _FakeHttpxClient:
            """
            Enter the fake client context.

            :returns: This fake client.
            """
            return self

        def __exit__(
            self,
            exc_type: object,
            exc: object,
            traceback: object,
        ) -> None:
            """
            Exit the fake client context.

            :param exc_type: Exception type from the context, or
                ``None``.
            :param exc: Exception instance from the context, or
                ``None``.
            :param traceback: Traceback from the context, or
                ``None``.
            :returns: None.
            """

        def get(self, url: str) -> httpx.Response:
            """
            Return a session response for the requested URL.

            :param url: Relative Omnigent session path, e.g.
                ``"/v1/sessions/conv%20with%20space"``.
            :returns: HTTP response with ``external_session_id``.
            """
            calls.append({"url": url})
            return httpx.Response(
                200,
                json={"external_session_id": "claude-session-from-api"},
            )

    monkeypatch.setattr(claude_native.httpx, "Client", _FakeHttpxClient)

    result = claude_native._fetch_external_session_id_for_redirect(
        base_url="http://ap.example",
        headers={"Authorization": "Bearer token"},
        session_id="conv with space",
    )

    assert result == "claude-session-from-api"
    assert calls == [
        {
            "base_url": "http://ap.example",
            "headers": {"Authorization": "Bearer token"},
            "timeout": 10.0,
            # A remote host keeps the environment's proxy — only loopback
            # targets, which a proxy cannot reach, opt out.
            "trust_env": True,
        },
        {"url": "/v1/sessions/conv%20with%20space"},
    ]


def test_align_working_directory_leave_action_cancels_resume(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Mismatched cwd, user chooses leave → no chdir, clear exception.

    Continuing would hand Claude a known-bad cwd and crash, so the
    third action exits before launch instead. The wrapper must not
    mutate cwd when the user chooses to leave.
    """
    from omnigent.harnesses.claude_native.state import write_launch_state

    recorded = tmp_path / "recorded-leave"
    recorded.mkdir()
    current = tmp_path / "current-leave"
    current.mkdir()
    monkeypatch.chdir(current)
    starting_cwd = Path.cwd().resolve()
    write_launch_state("conv_mismatch_leave", str(recorded.resolve()))

    monkeypatch.setattr(
        claude_native.click,
        "prompt",
        lambda *args, **kwargs: "leave",
    )

    with pytest.raises(click.ClickException, match="Resume cancelled"):
        claude_native._align_working_directory_with_session("conv_mismatch_leave")

    assert Path.cwd().resolve() == starting_cwd, (
        f"cwd must remain unchanged when user leaves; "
        f"started at {starting_cwd}, now at {Path.cwd().resolve()}"
    )


def test_align_working_directory_move_without_external_id_fails_loud(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A ``move`` action without an external Claude id raises explicitly.

    The normal picker only offers ``move`` when redirect is available,
    but this runtime invariant must not rely on ``assert`` because
    Python strips asserts under ``-O``.
    """
    from omnigent.harnesses.claude_native.state import write_launch_state

    recorded = tmp_path / "recorded-no-external"
    recorded.mkdir()
    current = tmp_path / "current-no-external"
    current.mkdir()
    monkeypatch.chdir(current)
    write_launch_state("conv_move_no_external", str(recorded.resolve()))
    monkeypatch.setattr(
        claude_native,
        "_fetch_external_session_id_for_redirect",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        claude_native,
        "_prompt_resume_workspace_action",
        lambda **kwargs: "move",
    )

    with pytest.raises(click.ClickException, match="no external session id"):
        claude_native._align_working_directory_with_session("conv_move_no_external")


def test_align_working_directory_raises_when_recorded_path_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Recorded path no longer exists → fail loud (no auto-create, no
    silent skip).

    Letting the launch proceed would only delay the failure:
    ``claude --resume`` cannot succeed without the original cwd,
    so Claude would exit immediately on launch with no
    explanation. Auto-creating the dir would surprise the user
    and mask the underlying "project moved / deleted" reality.
    The pre-flight error names the recorded path so the user
    can choose to recreate it, move the project back, or start a
    fresh session.
    """
    from omnigent.harnesses.claude_native.state import write_launch_state

    monkeypatch.chdir(tmp_path)
    missing = "/this/path/should/not/exist/anywhere/nope-abcxyz"
    write_launch_state("conv_missing", missing)

    # ``prompt`` MUST NOT be reached when neither switch nor
    # move is viable.
    def fake_prompt(*args: object, **kwargs: object) -> str:
        raise AssertionError(
            f"prompt must not be called when recorded path is missing and "
            f"move is unavailable; "
            f"args={args!r} kwargs={kwargs!r}"
        )

    monkeypatch.setattr(claude_native.click, "prompt", fake_prompt)

    with pytest.raises(click.ClickException) as excinfo:
        claude_native._align_working_directory_with_session("conv_missing")

    # The message MUST identify the missing path so the user knows
    # what to recreate. A generic error like "directory missing"
    # would leave them guessing which directory.
    assert missing in str(excinfo.value.message), (
        f"ClickException must include the missing path; got {excinfo.value.message!r}"
    )


@pytest.mark.parametrize("background", [False, True])
def test_align_working_directory_redirect_moves_transcript_and_updates_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    background: bool,
) -> None:
    """
    User-approved redirect moves Claude's transcript into the current cwd.

    This exercises the intended "move Claude" path without touching
    real ``~/.claude`` state: find the old transcript by external
    session id, write it into the current cwd's Claude project dir,
    rewrite top-level ``cwd`` values, remove the original transcript,
    and update Omnigent launch state so future resumes treat the
    current cwd as the session home.
    """
    from omnigent.harnesses.claude_native.state import read_launch_state, write_launch_state

    projects_dir = tmp_path / ".claude" / "projects"
    old_workspace = tmp_path / "old workspace"
    old_workspace.mkdir()
    current_workspace = tmp_path / "current workspace"
    current_workspace.mkdir()
    old_project_dir = projects_dir / claude_native._sanitize_claude_project_name(
        str(old_workspace.resolve())
    )
    old_project_dir.mkdir(parents=True)
    external_session_id = "claude-session-abc"
    source = old_project_dir / f"{external_session_id}.jsonl"
    original_lines = [
        json.dumps(
            {
                "type": "user",
                "cwd": str(old_workspace.resolve()),
                "sessionId": external_session_id,
            }
        ),
        json.dumps({"type": "assistant", "sessionId": external_session_id}),
        "",
    ]
    source.write_text("\n".join(original_lines) + "\n", encoding="utf-8")
    if background:
        sessions = projects_dir.parent / "sessions"
        sessions.mkdir()
        (sessions / f"{os.getppid()}.json").write_text(
            json.dumps({"sessionId": external_session_id, "kind": "bg"})
        )
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(projects_dir.parent))
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(
        claude_native,
        "_fetch_external_session_id_for_redirect",
        lambda **kwargs: external_session_id,
    )
    monkeypatch.setattr(claude_native.click, "prompt", lambda *args, **kwargs: "move")
    monkeypatch.chdir(current_workspace)
    write_launch_state("conv_redirect", str(old_workspace.resolve()))

    claude_native._align_working_directory_with_session(
        "conv_redirect",
        base_url="http://ap.example",
        headers={"Authorization": "Bearer token"},
    )

    target = (
        projects_dir
        / claude_native._sanitize_claude_project_name(str(current_workspace.resolve()))
        / f"{external_session_id}.jsonl"
    )
    state = read_launch_state("conv_redirect")
    assert state is not None
    assert state.working_directory == str(current_workspace.resolve())
    if background:
        assert source.read_text(encoding="utf-8") == "\n".join(original_lines) + "\n"
        assert not target.exists()
        return
    assert target.is_file(), f"redirect target {target} was not created"
    copied_payloads = [
        json.loads(line)
        for line in target.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert copied_payloads[0] == {
        "type": "user",
        "cwd": str(current_workspace.resolve()),
        "sessionId": external_session_id,
    }
    assert copied_payloads[1] == {
        "type": "assistant",
        "sessionId": external_session_id,
    }, "records without top-level cwd must be preserved aside from compact JSON formatting"
    assert not source.exists(), f"source transcript {source} should be removed after move"


def test_align_working_directory_redirect_replaces_stale_target(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Redirect replaces a stale same-id target and removes the source.

    A prior copy-based redirect left the old project with a duplicate
    transcript. Moving the session back to that project should not
    fail on the stale target; it should make the current project the
    only owner of the Claude session id.
    """
    from omnigent.harnesses.claude_native.state import read_launch_state, write_launch_state

    projects_dir = tmp_path / ".claude" / "projects"
    old_workspace = tmp_path / "old"
    old_workspace.mkdir()
    current_workspace = tmp_path / "current"
    current_workspace.mkdir()
    external_session_id = "claude-session-collision"
    old_project_dir = projects_dir / "old-project"
    old_project_dir.mkdir(parents=True)
    (old_project_dir / f"{external_session_id}.jsonl").write_text(
        json.dumps(
            {
                "cwd": str(old_workspace.resolve()),
                "sessionId": external_session_id,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    target_dir = projects_dir / claude_native._sanitize_claude_project_name(
        str(current_workspace.resolve())
    )
    target_dir.mkdir(parents=True)
    target = target_dir / f"{external_session_id}.jsonl"
    target.write_text('{"cwd":"do-not-overwrite"}\n', encoding="utf-8")
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(
        claude_native,
        "_fetch_external_session_id_for_redirect",
        lambda **kwargs: external_session_id,
    )
    monkeypatch.setattr(claude_native.click, "prompt", lambda *args, **kwargs: "move")
    monkeypatch.chdir(current_workspace)
    write_launch_state("conv_redirect_collision", str(old_workspace.resolve()))

    claude_native._align_working_directory_with_session(
        "conv_redirect_collision",
        base_url="http://ap.example",
        headers={},
    )

    assert json.loads(target.read_text(encoding="utf-8")) == {
        "cwd": str(current_workspace.resolve()),
        "sessionId": external_session_id,
    }
    source = old_project_dir / f"{external_session_id}.jsonl"
    assert not source.exists(), f"source transcript {source} should be removed after move"
    state = read_launch_state("conv_redirect_collision")
    assert state is not None
    assert state.working_directory == str(current_workspace.resolve())


def test_align_working_directory_redirect_works_when_recorded_path_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Missing recorded cwd can still resume when redirect is available.

    This is the recovery path for a moved/deleted project: the
    original directory cannot be switched to, but the local Claude
    transcript still exists under ``~/.claude/projects``. The prompt
    should offer redirect as the default and the helper should move
    the transcript instead of failing early.
    """
    from omnigent.harnesses.claude_native.state import read_launch_state, write_launch_state

    projects_dir = tmp_path / ".claude" / "projects"
    current_workspace = tmp_path / "current"
    current_workspace.mkdir()
    missing_workspace = tmp_path / "deleted"
    external_session_id = "claude-session-moved"
    old_project_dir = projects_dir / "deleted-project"
    old_project_dir.mkdir(parents=True)
    (old_project_dir / f"{external_session_id}.jsonl").write_text(
        json.dumps({"cwd": str(missing_workspace.resolve())}) + "\n",
        encoding="utf-8",
    )
    prompt_calls: list[dict[str, object]] = []

    def fake_prompt(
        prompt: str,
        *,
        type: click.Choice,
        default: str,
        show_choices: bool,
        err: bool,
    ) -> str:
        """Capture the redirect-only action set."""
        prompt_calls.append(
            {
                "prompt": prompt,
                "choices": tuple(type.choices),
                "default": default,
                "show_choices": show_choices,
                "err": err,
            }
        )
        return "move"

    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(
        claude_native,
        "_fetch_external_session_id_for_redirect",
        lambda **kwargs: external_session_id,
    )
    monkeypatch.setattr(claude_native.click, "prompt", fake_prompt)
    monkeypatch.chdir(current_workspace)
    write_launch_state("conv_missing_redirect", str(missing_workspace.resolve()))

    claude_native._align_working_directory_with_session(
        "conv_missing_redirect",
        base_url="http://ap.example",
        headers={},
    )

    assert prompt_calls == [
        {
            "prompt": "Resume action",
            "choices": ("move", "leave"),
            "default": "move",
            "show_choices": True,
            "err": True,
        }
    ]
    target = (
        projects_dir
        / claude_native._sanitize_claude_project_name(str(current_workspace.resolve()))
        / f"{external_session_id}.jsonl"
    )
    assert target.is_file(), f"redirect target {target} was not created"
    state = read_launch_state("conv_missing_redirect")
    assert state is not None
    assert state.working_directory == str(current_workspace.resolve())


# ── _clone_claude_transcript (forked clone) ─────────


def test_clone_claude_transcript_rewrites_session_and_cwd_into_clone_project_dir(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Cloning a fork transcript lands it in the CLONE's project dir with a
    rewritten sessionId/cwd and a preserved uuid chain.

    This is the core of the clone-transcript approach: the clone resumes
    in a DIFFERENT directory than the source (the worktree case that
    ``--fork-session`` could not handle, because Claude's ``--resume`` is
    cwd-scoped). The
    copied transcript must (1) be written under the clone workspace's
    project dir — not the source's — so plain ``--resume <our_uuid>``
    finds it; (2) carry the clone's own ``sessionId`` on every record so
    the bridge tracks the clone, not the original; (3) carry the clone's
    ``cwd``; (4) preserve the ``uuid``/``parentUuid`` chain verbatim so
    Claude can rebuild history; (5) leave the source transcript intact
    (the original session is untouched by a fork).
    """
    projects_dir = tmp_path / ".claude" / "projects"
    source_workspace = tmp_path / "source repo"
    source_workspace.mkdir()
    clone_workspace = tmp_path / "clone worktree"
    clone_workspace.mkdir()
    source_uuid = "11111111-1111-1111-1111-111111111111"
    target_uuid = "22222222-2222-2222-2222-222222222222"
    source_project_dir = projects_dir / claude_native._sanitize_claude_project_name(
        str(source_workspace.resolve())
    )
    source_project_dir.mkdir(parents=True)
    source_path = source_project_dir / f"{source_uuid}.jsonl"
    source_lines = [
        # A meta record with neither cwd nor sessionId — must pass through
        # untouched (proves we only rewrite the two fields, nothing else).
        json.dumps({"type": "summary", "leafUuid": "abc"}),
        # A user turn carrying cwd + sessionId + the chain root.
        json.dumps(
            {
                "type": "user",
                "cwd": str(source_workspace.resolve()),
                "sessionId": source_uuid,
                "uuid": "u1",
                "parentUuid": None,
            }
        ),
        # An assistant turn continuing the chain.
        json.dumps(
            {
                "type": "assistant",
                "cwd": str(source_workspace.resolve()),
                "sessionId": source_uuid,
                "uuid": "u2",
                "parentUuid": "u1",
            }
        ),
        "",
    ]
    source_path.write_text("\n".join(source_lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects_dir)

    result = claude_native._clone_claude_transcript(
        source_external_session_id=source_uuid,
        target_external_session_id=target_uuid,
        clone_workspace=clone_workspace.resolve(),
    )

    expected_target = (
        projects_dir
        / claude_native._sanitize_claude_project_name(str(clone_workspace.resolve()))
        / f"{target_uuid}.jsonl"
    )
    # The clone must land in the CLONE's project dir, not the source's —
    # this is the cross-dir fix that makes cwd-scoped --resume work in a
    # new worktree. A wrong path here means the worktree case still fails.
    assert result == expected_target
    assert expected_target.is_file(), f"clone transcript {expected_target} was not written"

    cloned_payloads = [
        json.loads(line)
        for line in expected_target.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    # Meta record passes through verbatim (only cwd/sessionId are rewritten).
    assert cloned_payloads[0] == {"type": "summary", "leafUuid": "abc"}
    # sessionId rewritten to the clone's uuid on every record that had one
    # — if any still said source_uuid, the bridge would track the original.
    assert all(p.get("sessionId") == target_uuid for p in cloned_payloads[1:])
    # cwd rewritten to the clone workspace — if it still pointed at the
    # source dir, Claude would reject the resume as a cwd mismatch.
    assert all(p["cwd"] == str(clone_workspace.resolve()) for p in cloned_payloads[1:])
    # uuid/parentUuid chain preserved verbatim — Claude rebuilds history
    # from it; rewriting these would orphan the turns.
    assert [(p["uuid"], p["parentUuid"]) for p in cloned_payloads[1:]] == [
        ("u1", None),
        ("u2", "u1"),
    ]

    # Source transcript untouched — a fork must not mutate the original.
    source_after = source_path.read_text(encoding="utf-8")
    assert f'"sessionId":"{source_uuid}"' in source_after.replace(" ", "")
    assert source_path.is_file()


# ── Side-chat boundary in a cloned transcript ─────────


def _clone_side_chat_source_with_boundary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    source_lines: list[str],
) -> tuple[Path | None, Path]:
    """Clone *source_lines* as a side chat; return the clone path (or None) and cwd."""
    projects_dir = tmp_path / ".claude" / "projects"
    source_workspace = tmp_path / "source repo"
    source_workspace.mkdir()
    clone_workspace = tmp_path / "clone worktree"
    clone_workspace.mkdir()
    source_uuid = "11111111-1111-1111-1111-111111111111"
    target_uuid = "22222222-2222-2222-2222-222222222222"
    source_project_dir = projects_dir / claude_native._sanitize_claude_project_name(
        str(source_workspace.resolve())
    )
    source_project_dir.mkdir(parents=True)
    source_path = source_project_dir / f"{source_uuid}.jsonl"
    source_path.write_text("\n".join(source_lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects_dir)
    cloned = claude_native._clone_claude_transcript(
        source_external_session_id=source_uuid,
        target_external_session_id=target_uuid,
        clone_workspace=clone_workspace.resolve(),
        side_chat_boundary=claude_native._SideChatCloneBoundary(
            omnigent_session_id="5cdbea97a2fb0c659bc09605401e2bb2",
            text=SIDE_REFERENCE_ONLY_INSTRUCTIONS,
            bridge_dir=clone_workspace / "bridge",
        ),
    )
    return cloned, clone_workspace.resolve()


def _boundary_record_of(cloned: Path) -> dict[str, Any]:
    """The hidden boundary record at the end of a cloned transcript."""
    records = [
        json.loads(line)
        for line in cloned.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    boundary = records[-1]
    assert boundary["type"] == "user"
    assert boundary["isMeta"] is True
    assert boundary["message"] == {"role": "user", "content": SIDE_REFERENCE_ONLY_INSTRUCTIONS}
    assert boundary["sessionId"] == "22222222-2222-2222-2222-222222222222"
    return boundary


def _chain_row(rtype: str, uuid: str, parent: str | None, offset: int) -> dict[str, Any]:
    """One chained transcript row with a staggered timestamp."""
    return {
        "type": rtype,
        "cwd": "/src",
        "sessionId": "11111111-1111-1111-1111-111111111111",
        "uuid": uuid,
        "parentUuid": parent,
        "timestamp": f"2026-11-30T10:00:{offset:02d}.000Z",
    }


def test_clone_carries_side_chat_boundary_chained_onto_live_leaf(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    The boundary chains onto the transcript's live leaf, not its last line.

    A native transcript ends in bookkeeping rows — ``last-prompt``,
    ``api-request``, ``file-history-snapshot`` — and can carry sidechain
    sub-agent rows and an abandoned branch mid-file. Claude resumes by
    walking ``parentUuid`` from the newest live record, so the boundary must
    hang off that record for the resumed conversation to end
    parent-history, boundary, new prompt — in that order.
    """
    cloned, clone_workspace = _clone_side_chat_source_with_boundary(
        monkeypatch,
        tmp_path,
        source_lines=[
            # Summary bookkeeping: not part of the chain.
            json.dumps({"type": "summary", "leafUuid": "abc"}),
            # Turn one, later abandoned by a retried prompt (a branch).
            json.dumps(_chain_row("user", "u1", None, 1)),
            json.dumps(_chain_row("assistant", "u2", "u1", 2)),
            # The retried prompt branches from u1; the active chain runs through it.
            json.dumps(_chain_row("user", "u3", "u1", 3)),
            json.dumps(_chain_row("assistant", "u4", "u3", 4)),
            # A sub-agent sidechain row after the chain: never the resume leaf.
            json.dumps({**_chain_row("user", "side1", "u4", 5), "isSidechain": True}),
            # The live chain ends on a system row, as a finished turn does.
            json.dumps({**_chain_row("system", "u5", "u4", 6), "subtype": "stop_hook_summary"}),
            # Trailing bookkeeping rows — the file's last lines, but not its leaf.
            json.dumps({"type": "last-prompt", "leafUuid": "u5", "sessionId": "1"}),
            json.dumps({"type": "api-request", "request": {}}),
            json.dumps({"type": "file-history-snapshot", "messageId": "u5"}),
        ],
    )

    assert cloned is not None
    boundary = _boundary_record_of(cloned)
    assert boundary["parentUuid"] == "u5"
    assert boundary["cwd"] == str(clone_workspace)
    # The stable uuid matches the rebuilt-transcript boundary for this session.
    assert boundary["uuid"] == claude_native._synthetic_claude_transcript_uuid(
        session_id="5cdbea97a2fb0c659bc09605401e2bb2",
        external_session_id="22222222-2222-2222-2222-222222222222",
        item=claude_native._side_chat_reference_boundary_item(SIDE_REFERENCE_ONLY_INSTRUCTIONS),
        index=0,
    )


def test_clone_boundary_skips_progress_tail(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``progress`` rows never become the resume leaf, matching Claude Code's writer."""
    cloned, _ = _clone_side_chat_source_with_boundary(
        monkeypatch,
        tmp_path,
        source_lines=[
            json.dumps(_chain_row("user", "u1", None, 1)),
            json.dumps(_chain_row("assistant", "u2", "u1", 2)),
            json.dumps(_chain_row("progress", "p1", "u2", 3)),
            json.dumps(_chain_row("progress", "p2", "p1", 4)),
        ],
    )

    assert cloned is not None
    assert _boundary_record_of(cloned)["parentUuid"] == "u2"


def test_clone_boundary_allows_attachment_tail(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An attachment row is a live chain end, so the boundary chains onto it."""
    cloned, _ = _clone_side_chat_source_with_boundary(
        monkeypatch,
        tmp_path,
        source_lines=[
            json.dumps(_chain_row("user", "u1", None, 1)),
            json.dumps(_chain_row("assistant", "u2", "u1", 2)),
            json.dumps(
                {
                    **_chain_row("attachment", "a1", "u2", 3),
                    "attachment": {"type": "queued_command", "prompt": "Ready."},
                }
            ),
        ],
    )

    assert cloned is not None
    assert _boundary_record_of(cloned)["parentUuid"] == "a1"


def test_clone_boundary_honors_checkpoint_after_rewind(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    After a rewind the boundary chains onto the checkpoint's live leaf.

    The abandoned branch sits later in the file than the live leaf, so the
    file's last chained record is the discarded tail. A rewound
    ``last-prompt`` checkpoint names where Claude actually resumes.
    """
    cloned, _ = _clone_side_chat_source_with_boundary(
        monkeypatch,
        tmp_path,
        source_lines=[
            json.dumps(_chain_row("user", "u1", None, 1)),
            json.dumps(_chain_row("assistant", "u2", "u1", 2)),
            # The abandoned turn: later in the file, but cut off by the rewind.
            json.dumps(_chain_row("user", "u3", "u2", 3)),
            json.dumps(_chain_row("assistant", "u4", "u3", 4)),
            # The rewind: back to u2, before the abandoned prompt.
            json.dumps(
                {
                    "type": "last-prompt",
                    "leafUuid": "u2",
                    "rewound": True,
                    "cutUuid": "u3",
                    "sessionId": "11111111-1111-1111-1111-111111111111",
                }
            ),
        ],
    )

    assert cloned is not None
    assert _boundary_record_of(cloned)["parentUuid"] == "u2"


def test_clone_boundary_pins_explicit_end_of_file_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    An explicit checkpoint selecting u1, with nothing after it, pins the leaf.

    Claude Code's checkpoint agreement only resets on a live record, so a
    ``last-prompt`` row with ``explicit: true`` and no record after it still
    selects its leaf on resume — everything later in the file, including
    records on the chain past that point, is discarded. The boundary must
    chain onto ``u1`` with them, or the side chat restores the discarded
    turns.
    """
    cloned, _ = _clone_side_chat_source_with_boundary(
        monkeypatch,
        tmp_path,
        source_lines=[
            json.dumps(_chain_row("user", "u1", None, 1)),
            json.dumps(_chain_row("assistant", "a2", "u1", 2)),
            json.dumps(_chain_row("user", "u3", "a2", 3)),
            json.dumps(
                {
                    "type": "last-prompt",
                    "lastPrompt": "Draft the plan.",
                    "leafUuid": "u1",
                    "explicit": True,
                    "sessionId": "11111111-1111-1111-1111-111111111111",
                }
            ),
        ],
    )

    assert cloned is not None
    assert _boundary_record_of(cloned)["parentUuid"] == "u1"


def test_clone_boundary_prefers_newest_record_for_mid_turn_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A checkpoint followed by live records chains onto the newest record.

    Claude Code resets its checkpoint agreement on every live row, so a
    transcript that continues past its last checkpoint (a parent forked
    mid-turn) resumes from the newest record, not the stale checkpoint.
    """
    cloned, _ = _clone_side_chat_source_with_boundary(
        monkeypatch,
        tmp_path,
        source_lines=[
            json.dumps(_chain_row("user", "u1", None, 1)),
            json.dumps(_chain_row("assistant", "u2", "u1", 2)),
            # Turn-end checkpoint, then the next (unfinished) turn's records.
            json.dumps({"type": "last-prompt", "leafUuid": "u2", "sessionId": "1"}),
            json.dumps(_chain_row("user", "u3", "u2", 3)),
            json.dumps(_chain_row("assistant", "u4", "u3", 4)),
        ],
    )

    assert cloned is not None
    assert _boundary_record_of(cloned)["parentUuid"] == "u4"


def test_clone_boundary_ignores_checkpoint_before_compaction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A checkpoint from before a ``compact_boundary`` row is stale.

    Claude Code clears its checkpoint state at a compaction boundary; the
    post-compaction segment chains from the boundary, so the boundary record
    must chain onto the compacted history, not the pre-compaction leaf.
    """
    cloned, _ = _clone_side_chat_source_with_boundary(
        monkeypatch,
        tmp_path,
        source_lines=[
            json.dumps(_chain_row("user", "u1", None, 1)),
            json.dumps(_chain_row("assistant", "u2", "u1", 2)),
            # A checkpoint that predates the compaction below it.
            json.dumps({"type": "last-prompt", "leafUuid": "u2", "sessionId": "1"}),
            # The compaction boundary: no parentUuid, as Claude writes it.
            json.dumps(
                {
                    "parentUuid": None,
                    "isSidechain": False,
                    "type": "system",
                    "subtype": "compact_boundary",
                    "content": "Conversation compacted",
                    "level": "info",
                    "uuid": "c1",
                    "compactMetadata": {"trigger": "auto", "postTokens": 10},
                    "timestamp": "2026-11-30T10:00:03.000Z",
                }
            ),
            # The post-compaction segment, starting from the boundary.
            json.dumps(_chain_row("user", "s1", "c1", 4)),
            json.dumps(_chain_row("assistant", "s2", "s1", 5)),
        ],
    )

    assert cloned is not None
    assert _boundary_record_of(cloned)["parentUuid"] == "s2"


def test_clone_boundary_chains_after_dangling_tool_use(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A parent interrupted mid-turn gets the boundary right after its dangling tool_use.

    Both transcripts place the boundary between the interrupted call and the
    side chat's own first turn; how Claude Code treats an unresolved trailing
    call when it builds the request is its own behavior, not something these
    record shapes assert.
    """
    cloned, clone_workspace = _clone_side_chat_source_with_boundary(
        monkeypatch,
        tmp_path,
        source_lines=[
            json.dumps(_chain_row("user", "u1", None, 1)),
            json.dumps(
                {
                    **_chain_row("assistant", "u2", "u1", 2),
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}
                        ],
                    },
                }
            ),
        ],
    )

    assert cloned is not None
    boundary = _boundary_record_of(cloned)
    assert boundary["parentUuid"] == "u2"
    # The rebuilt path orders its records the same way for the same tail: the
    # dangling call, then the boundary, then the side chat's own first turn.
    rebuilt = claude_native._claude_transcript_records_from_session_items(
        [
            {
                "id": "5cdbea97a2fb0000",
                "type": "function_call",
                "name": "Bash",
                "call_id": "toolu_1",
                "arguments": "{}",
            },
            {
                "id": "fb499e6b60525e56af49eff99a44dedf",
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Hi"}],
            },
        ],
        session_id="5cdbea97a2fb0c659bc09605401e2bb2",
        external_session_id="22222222-2222-2222-2222-222222222222",
        cwd=clone_workspace,
        bridge_dir=clone_workspace / "bridge",
        reference_boundary=SIDE_REFERENCE_ONLY_INSTRUCTIONS,
    )
    assert [(r["type"], r.get("isMeta") is True) for r in rebuilt] == [
        ("assistant", False),
        ("user", True),
        ("user", False),
    ]


def test_clone_boundary_clamps_timestamp_behind_history(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A clock behind the cloned history must not demote the boundary by timestamp."""
    cloned, _ = _clone_side_chat_source_with_boundary(
        monkeypatch,
        tmp_path,
        source_lines=[
            json.dumps(
                {
                    **_chain_row("user", "u1", None, 1),
                    "timestamp": "2999-01-01T00:00:00.500Z",
                }
            ),
        ],
    )

    assert cloned is not None
    assert _boundary_record_of(cloned)["timestamp"] == "2999-01-01T00:00:00.500Z"


def test_parse_claude_timestamp_compares_instants() -> None:
    """Timestamps compare as instants, so a dropped fraction cannot reorder them."""
    fractionless = claude_native._parse_claude_timestamp("2026-11-30T10:00:01Z")
    fractionful = claude_native._parse_claude_timestamp("2026-11-30T10:00:01.000Z")
    assert fractionless == fractionful
    # Under string comparison the earlier instant with a fraction would sort
    # above the later fraction-less one.
    assert claude_native._parse_claude_timestamp("2026-11-30T10:00:00.500Z") < (
        claude_native._parse_claude_timestamp("2026-11-30T10:00:01Z")
    )
    assert claude_native._parse_claude_timestamp("not a timestamp") is None


@pytest.mark.parametrize(
    "source_rows",
    [
        pytest.param(
            [
                {"type": "summary", "leafUuid": "abc"},
                {"type": "api-request", "request": {}},
            ],
            id="no-chained-record",
        ),
    ],
)
def test_clone_declines_side_chat_boundary_without_chained_records(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source_rows: list[dict[str, Any]],
) -> None:
    """
    A parent with no chained record is not cloned for a side chat.

    Nothing on the file's chain means nothing resumes and nothing reaches
    the model, so the clone is declined and no transcript is published —
    the caller's rebuild path takes over.
    """
    cloned, clone_workspace = _clone_side_chat_source_with_boundary(
        monkeypatch,
        tmp_path,
        source_lines=[json.dumps(row) for row in source_rows],
    )

    assert cloned is None
    target_dir = claude_native._claude_project_dir_for_cwd(clone_workspace)
    assert not (target_dir / "22222222-2222-2222-2222-222222222222.jsonl").exists()
    assert not list(target_dir.glob("*.tmp"))


@pytest.mark.parametrize(
    "source_rows",
    [
        pytest.param(
            [
                {
                    "type": "user",
                    "uuid": "m1",
                    "parentUuid": None,
                    "cwd": "/src",
                    "isMeta": True,
                    "message": {
                        "role": "user",
                        "content": "Use the parent's skill to run the checks.",
                    },
                    "timestamp": "2026-11-30T10:00:01.000Z",
                },
            ],
            id="hidden-instruction-only",
        ),
        pytest.param(
            [
                {
                    "type": "attachment",
                    "uuid": "a1",
                    "parentUuid": None,
                    "cwd": "/src",
                    "attachment": {"type": "queued_command", "prompt": "hi"},
                    "timestamp": "2026-11-30T10:00:01.000Z",
                },
                {
                    "type": "progress",
                    "uuid": "p1",
                    "parentUuid": "a1",
                    "cwd": "/src",
                    "timestamp": "2026-11-30T10:00:02.000Z",
                },
            ],
            id="attachment-and-progress-only",
        ),
    ],
)
def test_clone_fences_history_with_no_visible_conversation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source_rows: list[dict[str, Any]],
) -> None:
    """
    Copied history with no visible conversation still gets fenced.

    Hidden (``isMeta``) messages reach the model — a parent whose only copied
    message is a hidden skill instruction is fenced, not skipped. Attachment
    rows ride the chain as rendered system context, so they are fenced too;
    the trailing ``progress`` row never becomes the leaf.
    """
    cloned, _ = _clone_side_chat_source_with_boundary(
        monkeypatch,
        tmp_path,
        source_lines=[json.dumps(row) for row in source_rows],
    )

    assert cloned is not None
    boundary = _boundary_record_of(cloned)
    assert boundary["parentUuid"] == ("m1" if source_rows[0]["type"] == "user" else "a1")
    # The boundary sits after the inherited content, separating it from
    # anything the side chat sends next.
    texts = [
        (record["message"]["content"], record.get("isMeta") is True)
        for record in map(json.loads, cloned.read_text(encoding="utf-8").splitlines())
        if "message" in record
    ]
    expected = [(SIDE_REFERENCE_ONLY_INSTRUCTIONS, True)]
    if source_rows[0]["type"] == "user":
        expected = [("Use the parent's skill to run the checks.", True), *expected]
    assert texts == expected


def test_clone_boundary_write_failure_publishes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A failed boundary write leaves no clone and no partial file behind.

    The boundary is written into the clone's temp file before it is
    published, so a failure mid-write raises out of the clone, discards the
    whole clone, and the caller falls back to the item-history rebuild.
    """
    import click

    projects_dir = tmp_path / ".claude" / "projects"
    source_workspace = tmp_path / "source repo"
    source_workspace.mkdir()
    clone_workspace = tmp_path / "clone worktree"
    clone_workspace.mkdir()
    source_uuid = "11111111-1111-1111-1111-111111111111"
    target_uuid = "22222222-2222-2222-2222-222222222222"
    source_project_dir = projects_dir / claude_native._sanitize_claude_project_name(
        str(source_workspace.resolve())
    )
    source_project_dir.mkdir(parents=True)
    (source_project_dir / f"{source_uuid}.jsonl").write_text(
        json.dumps(_chain_row("user", "u1", None, 1)) + "\n", encoding="utf-8"
    )
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects_dir)

    def broken_record(*args: object, **kwargs: object) -> None:
        raise click.ClickException("boundary record exploded")

    monkeypatch.setattr(claude_native, "_side_chat_reference_boundary_record", broken_record)
    with pytest.raises(click.ClickException, match="boundary record exploded"):
        claude_native._clone_claude_transcript(
            source_external_session_id=source_uuid,
            target_external_session_id=target_uuid,
            clone_workspace=clone_workspace.resolve(),
            side_chat_boundary=claude_native._SideChatCloneBoundary(
                omnigent_session_id="5cdbea97a2fb0c659bc09605401e2bb2",
                text=SIDE_REFERENCE_ONLY_INSTRUCTIONS,
                bridge_dir=clone_workspace / "bridge",
            ),
        )

    target_dir = claude_native._claude_project_dir_for_cwd(clone_workspace.resolve())
    assert not (target_dir / f"{target_uuid}.jsonl").exists()
    assert not list(target_dir.glob("*.tmp"))


def test_clone_carries_side_chat_boundary_from_real_shaped_fixture(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A transcript shaped like a real Claude Code 2.1.325 parent carries the boundary.

    The fixture mirrors a real parent session's field set and row order —
    full user/assistant envelopes with prompt/turn metadata, runs of
    queued-command attachments around the prompt, a ``stop_hook_summary``
    system row, and the trailing ``last-prompt``, ``api-request``,
    ``atis-latch`` and ``cost-state`` bookkeeping, including a mid-file
    checkpoint that names an attachment row — with every payload replaced, so
    the clone path is exercised against realistic row shapes rather than
    hand-written minimal ones.
    """
    fixture = (
        Path(__file__).parent.parent.parent
        / "fixtures"
        / "claude_native"
        / "side_chat_parent.jsonl"
    )
    source_lines = fixture.read_text(encoding="utf-8").splitlines()
    cloned, _ = _clone_side_chat_source_with_boundary(
        monkeypatch, tmp_path, source_lines=source_lines
    )

    assert cloned is not None
    # The fixture's final checkpoint names its stop_hook_summary chain end.
    assert _boundary_record_of(cloned)["parentUuid"] == "u-fixture-6"
    records = [
        json.loads(line)
        for line in cloned.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    # Copied records keep the clone's own session id; cost-state rows drop out.
    assert all(
        record.get("sessionId") == "22222222-2222-2222-2222-222222222222"
        for record in records
        if record.get("sessionId")
    )
    assert all(record.get("type") != "cost-state" for record in records)


def test_clone_claude_transcript_returns_none_when_source_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    With no source transcript on this host, the clone helper returns
    ``None`` and writes nothing.

    The runner relies on this to fall back to a FRESH launch (rather than
    pointing ``--resume`` at a file that doesn't exist, which would leave
    ``external_session_id`` dangling). A non-None return — or a stray
    written file — would mean the fallback never triggers.
    """
    projects_dir = tmp_path / ".claude" / "projects"
    projects_dir.mkdir(parents=True)
    clone_workspace = tmp_path / "clone"
    clone_workspace.mkdir()
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects_dir)

    result = claude_native._clone_claude_transcript(
        source_external_session_id="00000000-0000-0000-0000-000000000000",
        target_external_session_id="99999999-9999-9999-9999-999999999999",
        clone_workspace=clone_workspace.resolve(),
    )

    # No source → no clone; the runner launches fresh.
    assert result is None
    # Nothing should have been written to the clone's project dir.
    clone_project_dir = projects_dir / claude_native._sanitize_claude_project_name(
        str(clone_workspace.resolve())
    )
    assert not clone_project_dir.exists() or not any(clone_project_dir.iterdir())


_BACKGROUND_LAUNCH_BLOCKS = [
    {
        "type": "text",
        "text": (
            "Async agent launched successfully.\nagentId: a46f605cc60f701a8\n"
            "The agent is working in the background. You will be notified "
            "automatically when it completes."
        ),
    }
]
_BACKGROUND_AGENT_HANDLE = {
    "isAsync": True,
    "status": "async_launched",
    "agentId": "a46f605cc60f701a8",
    "description": "Background module investigation",
    "prompt": "inspect the module for leaks",
    "outputFile": "/tmp/claude/tasks/a46f605cc60f701a8.output",
    "canReadOutputFile": True,
}
_BACKGROUND_SKILL_HANDLE = {
    "status": "forked",
    "background": True,
    "agentId": "b2c3d4e5f6a7b8c9d",
    "commandName": "/investigate",
    "result": "Forked skill launched in the background.",
}
_COMPLETED_AGENT_RESULT = {
    "status": "completed",
    "agentId": "c3d4e5f6a7b8c9d0e",
    "prompt": "summarize the module",
    "content": [{"type": "text", "text": "Summary ready."}],
    "totalDurationMs": 1200,
}
_FOREGROUND_SKILL_RESULT = {"status": "forked", "agentId": "d4e5f6a7b8c9d0e1f", "result": "done"}


def _claude_tool_result_record(
    uuid: str,
    parent_uuid: str | None,
    *,
    workspace: Path,
    session_uuid: str,
    call_id: str,
    content: object,
    tool_use_result: object,
) -> dict[str, object]:
    return {
        "type": "user",
        "cwd": str(workspace.resolve()),
        "sessionId": session_uuid,
        "uuid": uuid,
        "parentUuid": parent_uuid,
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": call_id, "content": content}],
        },
        "toolUseResult": tool_use_result,
    }


def test_clone_claude_transcript_detaches_live_background_subagent_handles(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A clone keeps a background launch's visible result but not the metadata
    handle Claude Code's resume scan uses to report that agent as orphaned.

    The clone is a new Claude session that cannot own the source's
    still-running agents; without this a side chat opened mid-fork receives a
    synthesized failed ``<task-notification>`` for the main chat's agent and
    the model answers it there. Completed and foreground results keep their
    metadata, and the source transcript is untouched.
    """
    projects_dir = tmp_path / ".claude" / "projects"
    source_workspace = tmp_path / "source"
    source_workspace.mkdir()
    clone_workspace = tmp_path / "clone"
    clone_workspace.mkdir()
    source_uuid = "11111111-1111-1111-1111-111111111111"
    target_uuid = "22222222-2222-2222-2222-222222222222"
    source_project_dir = projects_dir / claude_native._sanitize_claude_project_name(
        str(source_workspace.resolve())
    )
    source_project_dir.mkdir(parents=True)
    source_path = source_project_dir / f"{source_uuid}.jsonl"
    common = {"workspace": source_workspace, "session_uuid": source_uuid}
    records: list[dict[str, object]] = [
        {
            "type": "user",
            "cwd": str(source_workspace.resolve()),
            "sessionId": source_uuid,
            "uuid": "u1",
            "parentUuid": None,
            "message": {"role": "user", "content": "investigate the module in the background"},
        },
        {
            "type": "assistant",
            "cwd": str(source_workspace.resolve()),
            "sessionId": source_uuid,
            "uuid": "u2",
            "parentUuid": "u1",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_bg",
                        "name": "Agent",
                        "input": {"subagent_type": "fork", "prompt": "inspect the module"},
                    }
                ],
            },
        },
        _claude_tool_result_record(
            "u3",
            "u2",
            call_id="toolu_bg",
            content=_BACKGROUND_LAUNCH_BLOCKS,
            tool_use_result=_BACKGROUND_AGENT_HANDLE,
            **common,
        ),
        _claude_tool_result_record(
            "u4",
            "u3",
            call_id="toolu_skill",
            content="Forked skill launched in the background.",
            tool_use_result=_BACKGROUND_SKILL_HANDLE,
            **common,
        ),
        _claude_tool_result_record(
            "u5",
            "u4",
            call_id="toolu_sync",
            content="Summary ready.",
            tool_use_result=_COMPLETED_AGENT_RESULT,
            **common,
        ),
        _claude_tool_result_record(
            "u6",
            "u5",
            call_id="toolu_fg",
            content="done",
            tool_use_result=_FOREGROUND_SKILL_RESULT,
            **common,
        ),
    ]
    source_text = "".join(json.dumps(record) + "\n" for record in records)
    source_path.write_text(source_text, encoding="utf-8")
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects_dir)

    result = claude_native._clone_claude_transcript(
        source_external_session_id=source_uuid,
        target_external_session_id=target_uuid,
        clone_workspace=clone_workspace.resolve(),
    )

    assert result is not None and result.is_file()
    cloned = {
        payload["uuid"]: payload
        for payload in (
            json.loads(line) for line in result.read_text(encoding="utf-8").splitlines() if line
        )
    }
    # Live background handles become the JSON-safe string of the visible
    # result, the form Omnigent already writes for rebuilt tool results; the
    # model-visible content block is unchanged.
    assert cloned["u3"]["toolUseResult"] == json.dumps(
        _BACKGROUND_LAUNCH_BLOCKS, separators=(",", ":")
    )
    assert cloned["u3"]["message"] == records[2]["message"]
    assert cloned["u4"]["toolUseResult"] == json.dumps("Forked skill launched in the background.")
    assert cloned["u4"]["message"] == records[3]["message"]
    for payload in (cloned["u3"], cloned["u4"]):
        assert not isinstance(json.loads(payload["toolUseResult"]), dict)
    # Results that owe no notification keep Claude's own metadata.
    assert cloned["u5"]["toolUseResult"] == _COMPLETED_AGENT_RESULT
    assert cloned["u6"]["toolUseResult"] == _FOREGROUND_SKILL_RESULT
    # The clone rewrite itself is unchanged: new session id, clone cwd, chain kept.
    assert all(payload["sessionId"] == target_uuid for payload in cloned.values())
    assert all(payload["cwd"] == str(clone_workspace.resolve()) for payload in cloned.values())
    assert [(payload["uuid"], payload["parentUuid"]) for payload in cloned.values()] == [
        ("u1", None),
        ("u2", "u1"),
        ("u3", "u2"),
        ("u4", "u3"),
        ("u5", "u4"),
        ("u6", "u5"),
    ]
    assert source_path.read_text(encoding="utf-8") == source_text


def test_copy_transcript_with_cwd_keeps_background_handles_for_the_same_session(
    tmp_path: Path,
) -> None:
    """
    Moving a session's own transcript between project dirs keeps the handle:
    that Claude process really did exit, so its orphan accounting must still run.
    """
    record = _claude_tool_result_record(
        "u1",
        None,
        workspace=tmp_path / "old",
        session_uuid="11111111-1111-1111-1111-111111111111",
        call_id="toolu_bg",
        content=_BACKGROUND_LAUNCH_BLOCKS,
        tool_use_result=_BACKGROUND_AGENT_HANDLE,
    )
    source = tmp_path / "source.jsonl"
    source.write_text(json.dumps(record) + "\n", encoding="utf-8")
    target = tmp_path / "target.jsonl"

    claude_native._copy_transcript_with_cwd(source=source, target=target, current=tmp_path)

    moved = json.loads(target.read_text(encoding="utf-8"))
    assert moved["toolUseResult"] == _BACKGROUND_AGENT_HANDLE
    assert moved["cwd"] == str(tmp_path)


def test_clone_claude_transcript_drops_the_source_cost(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A fork counts its own spend, so its clone drops the source's ``cost-state``.

    Claude restores its running cost from that record on ``--resume``; a clone
    that kept it would start the fork at the source's total and count that
    spend twice. Moving a session's own transcript keeps the record.
    """
    projects_dir = tmp_path / ".claude" / "projects"
    source_workspace = tmp_path / "source"
    source_workspace.mkdir()
    clone_workspace = tmp_path / "clone"
    clone_workspace.mkdir()
    source_uuid = "11111111-1111-1111-1111-111111111111"
    source_path = (
        projects_dir
        / claude_native._sanitize_claude_project_name(str(source_workspace.resolve()))
        / f"{source_uuid}.jsonl"
    )
    source_path.parent.mkdir(parents=True)
    turn = {
        "type": "user",
        "cwd": str(source_workspace.resolve()),
        "sessionId": source_uuid,
        "uuid": "u1",
        "parentUuid": None,
    }
    cost_state = claude_native._claude_cost_state_record(source_uuid, 2.5)
    source_path.write_text(
        "".join(json.dumps(record) + "\n" for record in (turn, cost_state)), encoding="utf-8"
    )
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects_dir)

    clone = claude_native._clone_claude_transcript(
        source_external_session_id=source_uuid,
        target_external_session_id="22222222-2222-2222-2222-222222222222",
        clone_workspace=clone_workspace.resolve(),
    )
    moved = tmp_path / "moved.jsonl"
    claude_native._copy_transcript_with_cwd(source=source_path, target=moved, current=tmp_path)

    assert clone is not None
    cloned_types = [json.loads(line)["type"] for line in clone.read_text().splitlines()]
    assert cloned_types == ["user"]
    moved_records = [json.loads(line) for line in moved.read_text().splitlines()]
    assert moved_records[-1] == cost_state


def test_clone_claude_transcript_repairs_stale_image_duplication(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A fork's FIRST launch must not replay a stale duplicated transcript.

    The clone path byte-copies the source's local JSONL, so a transcript
    synthesized before the ``toolUseResult`` redaction fix (image base64
    in both the structured content and the metadata) — or one holding an
    MCP screenshot as a raw string — would overflow the clone's first
    ``--resume`` before any later rebuild could heal it. The copy must
    repair image- and PDF-bearing tool-result records on the way through:
    exactly one structured copy per payload, redacted metadata, and no
    string-valued content carrying base64. Records without image
    duplication must pass through unchanged.
    """
    projects_dir = tmp_path / ".claude" / "projects"
    source_workspace = tmp_path / "source repo"
    source_workspace.mkdir()
    clone_workspace = tmp_path / "clone worktree"
    clone_workspace.mkdir()
    source_uuid = "11111111-1111-1111-1111-111111111111"
    target_uuid = "22222222-2222-2222-2222-222222222222"
    source_project_dir = projects_dir / claude_native._sanitize_claude_project_name(
        str(source_workspace.resolve())
    )
    source_project_dir.mkdir(parents=True)
    source_path = source_project_dir / f"{source_uuid}.jsonl"

    b64_structured = "iVBORw0KGgo" + "K" * 4000 + "="
    b64_mcp = _TINY_PNG_BASE64
    image_block = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": b64_structured},
    }
    mcp_object = {"type": "image", "data": b64_mcp, "mimeType": "image/png"}
    mixed_string = "screenshot taken\n" + json.dumps(mcp_object, separators=(",", ":"))
    stale_structured = {
        "type": "user",
        "cwd": str(source_workspace.resolve()),
        "sessionId": source_uuid,
        "uuid": "u1",
        "parentUuid": None,
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": [image_block]}
            ],
        },
        # Pre-fix metadata: the verbatim block array, base64 included.
        "toolUseResult": json.dumps([image_block], separators=(",", ":")),
    }
    stale_mixed = {
        "type": "user",
        "cwd": str(source_workspace.resolve()),
        "sessionId": source_uuid,
        "uuid": "u2",
        "parentUuid": "u1",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_2", "content": mixed_string}
            ],
        },
        # Pre-fix metadata for the unparseable mixed string: a JSON
        # string literal that still embeds the full payload.
        "toolUseResult": json.dumps(mixed_string),
    }
    plain_result = {
        "type": "user",
        "cwd": str(source_workspace.resolve()),
        "sessionId": source_uuid,
        "uuid": "u3",
        "parentUuid": "u2",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_3", "content": "file written"}
            ],
        },
        "toolUseResult": json.dumps("file written"),
    }
    b64_pdf = base64.b64encode(b"%PDF-1.7\n" + b"0" * 3000).decode()
    pdf_blocks = [
        {"type": "text", "text": "PDF file read: report.pdf"},
        {
            "type": "document",
            "source": {"type": "base64", "media_type": "application/pdf", "data": b64_pdf},
        },
    ]
    pdf_string = json.dumps(pdf_blocks, separators=(",", ":"))
    stale_pdf = {
        "type": "user",
        "cwd": str(source_workspace.resolve()),
        "sessionId": source_uuid,
        "uuid": "u4",
        "parentUuid": "u3",
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "toolu_4", "content": pdf_string}],
        },
        "toolUseResult": claude_native._json_safe_tool_use_result(pdf_string),
    }
    b64_native_pdf = base64.b64encode(b"%PDF-1.7\n" + b"1" * 3000).decode()
    native_pdf_blocks = [
        {"type": "text", "text": "PDF file read: notes.pdf"},
        {
            "type": "document",
            "source": {"type": "base64", "media_type": "application/pdf", "data": b64_native_pdf},
        },
    ]
    native_pdf = {
        "type": "user",
        "cwd": str(source_workspace.resolve()),
        "sessionId": source_uuid,
        "uuid": "u5",
        "parentUuid": "u4",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_5", "content": native_pdf_blocks}
            ],
        },
        # Older Claude Code kept the payload in its own Read metadata.
        "toolUseResult": {"type": "pdf", "file": {"base64": b64_native_pdf, "originalSize": 3009}},
    }
    stripped_pdf_meta = {"type": "pdf", "file": {"base64": "", "originalSize": 3009}}
    stripped_native_pdf = {
        **native_pdf,
        "uuid": "u6",
        "parentUuid": "u5",
        "toolUseResult": stripped_pdf_meta,
    }
    b64_native_image = "iVBORw0KGgo" + "L" * 4000 + "="
    native_image_block = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": b64_native_image},
    }
    stripped_image_meta = {
        "type": "image",
        "file": {"base64": "", "type": "image/png", "originalSize": 3009},
    }
    native_image = {
        **native_pdf,
        "uuid": "u7",
        "parentUuid": "u6",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_7", "content": [native_image_block]}
            ],
        },
        "toolUseResult": {
            **stripped_image_meta,
            "file": {**stripped_image_meta["file"], "base64": b64_native_image},
        },
    }
    source_path.write_text(
        "".join(
            json.dumps(record) + "\n"
            for record in (
                stale_structured,
                stale_mixed,
                plain_result,
                stale_pdf,
                native_pdf,
                stripped_native_pdf,
                native_image,
            )
        ),
        encoding="utf-8",
    )
    source_text = source_path.read_text(encoding="utf-8")
    assert source_text.count(b64_structured) == 2, "pre-fix wedged state"
    assert source_text.count(b64_mcp) == 2, "pre-fix wedged state"
    assert source_text.count(b64_native_pdf) == 3
    assert source_text.count(b64_native_image) == 2
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects_dir)

    result = claude_native._clone_claude_transcript(
        source_external_session_id=source_uuid,
        target_external_session_id=target_uuid,
        clone_workspace=clone_workspace.resolve(),
    )

    assert result is not None
    text = result.read_text(encoding="utf-8")
    assert text.count(b64_structured) == 1, "first-launch transcript must be repaired"
    assert text.count(b64_mcp) == 1, "first-launch transcript must be repaired"
    records = [json.loads(line) for line in text.splitlines() if line.strip()]
    # Structured duplicate: content keeps the one image copy, metadata redacted.
    content_one = records[0]["message"]["content"][0]["content"]
    assert content_one == [image_block]
    repaired_result = json.loads(records[0]["toolUseResult"])
    assert b64_structured not in json.dumps(repaired_result)
    assert repaired_result[0]["source"]["media_type"] == "image/png"
    # MCP mixed string: normalized to a text+image block list, metadata repaired.
    content_two = records[1]["message"]["content"][0]["content"]
    assert content_two == [
        {"type": "text", "text": "screenshot taken"},
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": b64_mcp},
        },
    ]
    assert b64_mcp not in records[1]["toolUseResult"]
    # No image duplication: the plain record is preserved untouched.
    assert records[2]["message"]["content"][0]["content"] == "file written"
    assert records[2]["toolUseResult"] == json.dumps("file written")
    # A PDF replayed as a raw string becomes a document block, kept once.
    assert records[3]["message"]["content"][0]["content"] == pdf_blocks
    assert text.count(b64_pdf) == 1
    # Claude Code's Read metadata keeps its native shape, as current releases store it.
    assert records[4]["message"]["content"][0]["content"] == native_pdf_blocks
    assert records[4]["toolUseResult"] == stripped_pdf_meta
    assert records[5]["message"]["content"][0]["content"] == native_pdf_blocks
    assert records[5]["toolUseResult"] == stripped_pdf_meta
    assert text.count(b64_native_pdf) == 2
    assert records[6]["message"]["content"][0]["content"] == [native_image_block]
    assert records[6]["toolUseResult"] == stripped_image_meta
    assert text.count(b64_native_image) == 1
    # The fork must not mutate the source session's transcript.
    assert source_path.read_text(encoding="utf-8") == source_text


@pytest.mark.parametrize(
    "case",
    [
        "invalid-base64",
        "under-floor-jpeg",
        "non-image-bytes",
        "mime-mismatch",
        "riff-not-webp",
    ],
)
def test_clone_claude_transcript_leaves_invalid_image_shaped_text_unchanged(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    The fork sanitizer must not "repair" text that only looks like an image.

    A cloned record whose tool_result content is image-shaped text with
    an invalid payload passes the same validation guard as the rebuild
    path: no block conversion, no metadata rewrite — the record arrives
    exactly as copied (modulo the usual cwd/sessionId rewrites).
    """
    projects_dir = tmp_path / ".claude" / "projects"
    source_workspace = tmp_path / "source repo"
    source_workspace.mkdir()
    clone_workspace = tmp_path / "clone worktree"
    clone_workspace.mkdir()
    source_uuid = "11111111-1111-1111-1111-111111111111"
    target_uuid = "22222222-2222-2222-2222-222222222222"
    source_project_dir = projects_dir / claude_native._sanitize_claude_project_name(
        str(source_workspace.resolve())
    )
    source_project_dir.mkdir(parents=True)
    source_path = source_project_dir / f"{source_uuid}.jsonl"
    if case == "invalid-base64":
        fake_data, fake_mime = "not!valid!base64", "image/png"
    elif case == "under-floor-jpeg":
        fake_data, fake_mime = _UNDER_FLOOR_JPEGS["soi-eoi"], "image/jpeg"
    elif case == "non-image-bytes":
        fake_data, fake_mime = base64.b64encode(b"plain text " * 8).decode(), "image/png"
    elif case == "mime-mismatch":
        fake_data, fake_mime = _TINY_PNG_BASE64, "image/jpeg"
    else:
        fake_data = base64.b64encode(b"RIFF" + b"\x00" * 4 + b"AVI " + b"\x00" * 40).decode()
        fake_mime = "image/webp"
    fake_text = json.dumps({"type": "image", "data": fake_data, "mimeType": fake_mime})
    record = {
        "type": "user",
        "cwd": str(source_workspace.resolve()),
        "sessionId": source_uuid,
        "uuid": "u1",
        "parentUuid": None,
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": fake_text}],
        },
        "toolUseResult": json.dumps(fake_text),
    }
    source_path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects_dir)

    result = claude_native._clone_claude_transcript(
        source_external_session_id=source_uuid,
        target_external_session_id=target_uuid,
        clone_workspace=clone_workspace.resolve(),
    )

    assert result is not None
    cloned = [json.loads(line) for line in result.read_text(encoding="utf-8").splitlines()]
    assert cloned[0]["message"]["content"][0]["content"] == fake_text
    assert cloned[0]["toolUseResult"] == json.dumps(fake_text)


def _stale_duplicated_jpeg_record(b64: str) -> dict[str, Any]:
    """A pre-fix synthesized record: image base64 in content AND metadata."""
    image_block = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/jpeg", "data": b64},
    }
    return {
        "type": "user",
        "sessionId": "sid",
        "uuid": "u1",
        "parentUuid": None,
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": [image_block]}
            ],
        },
        "toolUseResult": json.dumps([image_block], separators=(",", ":")),
    }


def _decoded_payload_copies(record: object, raw: bytes) -> int:
    """Count copies of *raw* by decoding, defeating wrapping and JSON escapes.

    A canonical-substring search cannot see a duplicate stored in the producer's
    wrapped spelling, which is exactly how one hid from an earlier fix.
    """
    run = re.compile(r"[A-Za-z0-9+/=\s]{64,}")

    def _strings(value: object) -> Iterator[str]:
        if isinstance(value, str):
            yield value
            try:
                nested = json.loads(value)
            except (json.JSONDecodeError, ValueError):
                return
            if isinstance(nested, (dict, list, str)):
                yield from _strings(nested)
        elif isinstance(value, dict):
            for item in value.values():
                yield from _strings(item)
        elif isinstance(value, list):
            for item in value:
                yield from _strings(item)

    copies = 0
    for text in _strings(record):
        for candidate in run.findall(text):
            compact = "".join(candidate.split())
            padded = compact + "=" * (-len(compact) % 4)
            try:
                if raw in base64.b64decode(padded, validate=False):
                    copies += 1
            except (binascii.Error, ValueError):
                continue
    return copies


def _wrapped_image_spellings() -> tuple[bytes, dict[str, str]]:
    """A realistic PNG payload in every base64 spelling a producer may emit."""
    raw = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 28
    canonical = base64.b64encode(raw).decode()
    return raw, {
        "canonical": canonical,
        "mime-wrapped": "\n".join(canonical[i : i + 76] for i in range(0, len(canonical), 76)),
        "crlf-wrapped": "\r\n".join(canonical[i : i + 64] for i in range(0, len(canonical), 64)),
        "unpadded": canonical.rstrip("="),
        "space-separated": " ".join(canonical[i : i + 40] for i in range(0, len(canonical), 40)),
    }


def _assert_provider_ready_image(block: dict[str, Any], raw: bytes, canonical: str) -> None:
    """Assert a rebuilt block is exactly what the provider accepts.

    The provider validates ``source.data`` strictly and rejected a whole request
    on a wrapped payload (``invalid base64 image data: Invalid symbol 13, offset
    76``), so the emitted spelling — not just the bytes — is the contract.
    """
    data = block["source"]["data"]
    assert data == canonical, "structured payload must be canonical standard base64"
    assert not any(character.isspace() for character in data)
    assert "\\" not in data
    assert len(data) % 4 == 0
    # Provider compatibility: strict decoding must succeed on the emitted string.
    assert base64.b64decode(data, validate=True) == raw


@pytest.mark.parametrize(
    "spelling",
    ["canonical", "mime-wrapped", "crlf-wrapped", "unpadded", "space-separated"],
)
@pytest.mark.parametrize("stored", ["source-shaped", "mcp-shaped", "nested-escaped"])
def test_rebuilt_image_block_is_canonical_for_the_provider(spelling: str, stored: str) -> None:
    """Every valid payload reaches the model as canonical base64.

    A real hosted smoke failed 4/4 attempts at 0 tokens because the
    Anthropic-shaped passthrough kept the producer's CRLF wrapping — the shape
    the affected session actually stores. Bytes were intact throughout; only the
    spelling was fatal.
    """
    raw, spellings = _wrapped_image_spellings()
    canonical = base64.b64encode(raw).decode()
    payload = spellings[spelling]
    if stored == "mcp-shaped":
        output = json.dumps(
            {"type": "image", "data": payload, "mimeType": "image/png"}, separators=(",", ":")
        )
    else:
        blocks = [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": payload},
            }
        ]
        output = json.dumps(blocks, separators=(",", ":"))
        if stored == "nested-escaped":
            # A JSON document nested inside a JSON string, as metadata stores it.
            output = json.loads(json.dumps(output))

    records = _image_output_records(output)
    record = records[0]
    content = record["message"]["content"][0]["content"]
    assert isinstance(content, list)
    _assert_provider_ready_image(content[-1], raw, canonical)
    assert _decoded_payload_copies(record, raw) == 1
    assert _decoded_payload_copies(record["toolUseResult"], raw) == 0


@pytest.mark.parametrize(
    "spelling",
    ["canonical", "mime-wrapped", "crlf-wrapped", "unpadded", "space-separated"],
)
@pytest.mark.parametrize("path", ["clone-string", "clone-list", "cwd-copy"])
def test_repair_paths_emit_canonical_source_data(spelling: str, path: str, tmp_path: Path) -> None:
    """Clone repair and the cwd copy canonicalize the same way."""
    raw, spellings = _wrapped_image_spellings()
    canonical = base64.b64encode(raw).decode()
    blocks = [
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": spellings[spelling]},
        }
    ]
    serialized = json.dumps(blocks, separators=(",", ":"))

    if path == "cwd-copy":
        source = tmp_path / "source.jsonl"
        target = tmp_path / "target.jsonl"
        source.write_text(
            json.dumps(
                {
                    "type": "user",
                    "cwd": "/old/workspace",
                    "sessionId": "11111111-1111-1111-1111-111111111111",
                    "uuid": "u1",
                    "parentUuid": None,
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "t", "content": serialized}
                        ],
                    },
                    "toolUseResult": json.dumps(serialized),
                }
            )
            + "\n",
            encoding="utf-8",
        )
        claude_native._copy_transcript_with_cwd(source=source, target=target, current=tmp_path)
        record = next(json.loads(line) for line in target.read_text().splitlines() if line.strip())
    else:
        inner: Any = serialized if path == "clone-string" else blocks
        record = {
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t", "content": inner}],
            },
            "toolUseResult": json.dumps(inner if isinstance(inner, str) else json.dumps(inner)),
        }
        claude_native._sanitize_cloned_tool_result_record(record)

    content = record["message"]["content"][0]["content"]
    assert isinstance(content, list)
    _assert_provider_ready_image(content[-1], raw, canonical)
    assert _decoded_payload_copies(record, raw) == 1
    assert _decoded_payload_copies(record["toolUseResult"], raw) == 0


@pytest.mark.parametrize(
    "spelling",
    ["canonical", "mime-wrapped", "crlf-wrapped", "unpadded", "space-separated"],
)
@pytest.mark.parametrize("shape", ["string", "list"])
def test_clone_repair_leaves_one_payload_copy_in_any_spelling(spelling: str, shape: str) -> None:
    """Canonicalizing the content must not hide the metadata duplicate.

    The rebuilt block carries canonical base64 while metadata keeps the
    producer's original spelling, so an exact-substring guard skipped the record
    and left two bytes-equal copies. Counting decoded bytes across the whole
    record is what makes that visible.
    """
    raw, spellings = _wrapped_image_spellings()
    payload = spellings[spelling]
    if shape == "list":
        inner: Any = [{"type": "image", "data": payload, "mimeType": "image/png"}]
        metadata = json.dumps(json.dumps(inner))
    else:
        inner = json.dumps(
            {"type": "image", "data": payload, "mimeType": "image/png"}, separators=(",", ":")
        )
        metadata = json.dumps(inner)
    record: dict[str, Any] = {
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": inner}],
        },
        "toolUseResult": metadata,
    }
    assert _decoded_payload_copies(record, raw) >= 2, "pre-repair wedged state"

    claude_native._sanitize_cloned_tool_result_record(record)

    assert _decoded_payload_copies(record, raw) == 1
    assert _decoded_payload_copies(record["toolUseResult"], raw) == 0


@pytest.mark.parametrize(
    "spelling",
    ["canonical", "mime-wrapped", "crlf-wrapped", "unpadded", "space-separated"],
)
def test_reconstruction_and_cwd_copy_keep_one_payload_copy(spelling: str, tmp_path: Path) -> None:
    """Cold-resume synthesis and the cwd copy hold the same invariant."""
    raw, spellings = _wrapped_image_spellings()
    payload = spellings[spelling]
    output = json.dumps(
        {"type": "image", "data": payload, "mimeType": "image/png"}, separators=(",", ":")
    )

    records = _image_output_records(output)
    assert _decoded_payload_copies(records[0], raw) == 1

    source = tmp_path / "source.jsonl"
    target = tmp_path / "target.jsonl"
    stale = {
        "type": "user",
        "cwd": "/old/workspace",
        "sessionId": "11111111-1111-1111-1111-111111111111",
        "uuid": "u1",
        "parentUuid": None,
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": output}],
        },
        "toolUseResult": json.dumps(output),
    }
    source.write_text(json.dumps(stale) + "\n", encoding="utf-8")

    claude_native._copy_transcript_with_cwd(source=source, target=target, current=tmp_path)

    copied = [json.loads(line) for line in target.read_text().splitlines() if line.strip()]
    assert _decoded_payload_copies(copied, raw) == 1


def _oversized_invalid_image_object(marker: str) -> tuple[str, str]:
    """Return a valid-JSON MCP image object whose payload fails the gate.

    Large enough to cross the collapse threshold, so normalization drops it for
    a placeholder and reports ``dropped_oversized_image``.
    """
    payload = base64.b64encode(marker.encode() + b"not an image " * 4_000).decode()
    return payload, json.dumps(
        {"type": "image", "data": payload, "mimeType": "image/png"}, separators=(",", ":")
    )


@pytest.mark.parametrize("spelling", ["string", "errored-string", "list"])
def test_clone_repair_collapses_a_dropped_oversized_payload(spelling: str) -> None:
    """A payload normalization *dropped* must not survive clone repair.

    The sanitizer used to project straight to ``.blocks``; a placeholder carries
    no image payload, so the repair skipped the record and left the original
    base64 in both ``tool_result`` content and ``toolUseResult``.
    """
    payload, image_object = _oversized_invalid_image_object("clone")
    errored = spelling == "errored-string"
    content: Any = {
        "string": image_object,
        "errored-string": f"Error: {image_object}",
        "list": [{"type": "image", "data": payload, "mimeType": "image/png"}],
    }[spelling]
    record: dict[str, Any] = {
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": content}],
        },
        "toolUseResult": json.dumps(content if isinstance(content, str) else json.dumps(content)),
    }
    assert json.dumps(record).count(payload) == 2, "pre-repair wedged state"

    claude_native._sanitize_cloned_tool_result_record(record)

    blob = json.dumps(record)
    assert blob.count(payload) == 0
    assert len(blob) < len(payload) // 10
    repaired = record["message"]["content"][0]["content"]
    assert isinstance(repaired, list)
    assert "omitted from history" in json.dumps(repaired)
    assert payload not in json.dumps(record["toolUseResult"])
    if errored:
        assert repaired[0] == {"type": "text", "text": "Error:"}


def test_clone_and_cwd_copy_paths_both_collapse_a_dropped_payload(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Both transcript-copy entry points repair a dropped-payload record."""
    projects_dir = tmp_path / ".claude" / "projects"
    source_workspace = tmp_path / "source repo"
    source_workspace.mkdir()
    clone_workspace = tmp_path / "clone worktree"
    clone_workspace.mkdir()
    source_uuid = "11111111-1111-1111-1111-111111111111"
    target_uuid = "22222222-2222-2222-2222-222222222222"
    source_project_dir = projects_dir / claude_native._sanitize_claude_project_name(
        str(source_workspace.resolve())
    )
    source_project_dir.mkdir(parents=True)
    source_path = source_project_dir / f"{source_uuid}.jsonl"
    payload, image_object = _oversized_invalid_image_object("paths")
    record = {
        "type": "user",
        "cwd": str(source_workspace.resolve()),
        "sessionId": source_uuid,
        "uuid": "u1",
        "parentUuid": None,
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": image_object}
            ],
        },
        "toolUseResult": json.dumps(image_object),
    }
    source_path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    source_text = source_path.read_text(encoding="utf-8")
    assert source_text.count(payload) == 2, "pre-repair wedged state"
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects_dir)

    cloned = claude_native._clone_claude_transcript(
        source_external_session_id=source_uuid,
        target_external_session_id=target_uuid,
        clone_workspace=clone_workspace.resolve(),
    )
    assert cloned is not None
    assert cloned.read_text(encoding="utf-8").count(payload) == 0

    redirected = tmp_path / "redirected.jsonl"
    claude_native._copy_transcript_with_cwd(
        source=source_path, target=redirected, current=clone_workspace.resolve()
    )
    assert redirected.read_text(encoding="utf-8").count(payload) == 0
    # Neither copy path mutates the source transcript.
    assert source_path.read_text(encoding="utf-8") == source_text


def test_clone_claude_transcript_repairs_progressive_jpeg_duplication(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A stale two-copy progressive JPEG repairs to one on fork clone.

    Before the multi-scan JPEG parser fix, a progressive JPEG stayed raw
    (validator rejected it), so the clone sanitizer could not recognize
    the record's image and left both payload copies in place. The clone
    must now repair the first-launch transcript to exactly one copy.
    """
    projects_dir = tmp_path / ".claude" / "projects"
    source_workspace = tmp_path / "source repo"
    source_workspace.mkdir()
    clone_workspace = tmp_path / "clone worktree"
    clone_workspace.mkdir()
    source_uuid = "11111111-1111-1111-1111-111111111111"
    target_uuid = "22222222-2222-2222-2222-222222222222"
    source_project_dir = projects_dir / claude_native._sanitize_claude_project_name(
        str(source_workspace.resolve())
    )
    source_project_dir.mkdir(parents=True)
    source_path = source_project_dir / f"{source_uuid}.jsonl"
    b64 = _TINY_PROGRESSIVE_JPEG_BASE64
    source_path.write_text(json.dumps(_stale_duplicated_jpeg_record(b64)) + "\n", encoding="utf-8")
    assert source_path.read_text(encoding="utf-8").count(b64) == 2, "pre-fix wedged state"
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects_dir)

    result = claude_native._clone_claude_transcript(
        source_external_session_id=source_uuid,
        target_external_session_id=target_uuid,
        clone_workspace=clone_workspace.resolve(),
    )

    assert result is not None
    text = result.read_text(encoding="utf-8")
    assert text.count(b64) == 1
    record = json.loads(text.splitlines()[0])
    content = record["message"]["content"][0]["content"]
    assert content[0]["source"]["data"] == b64
    assert b64 not in json.dumps(json.loads(record["toolUseResult"]))


def test_copy_transcript_with_cwd_repairs_progressive_jpeg_duplication(
    tmp_path: Path,
) -> None:
    """
    The cwd-redirect copy path gets the same first-launch repair.

    ``_copy_transcript_with_cwd`` without ``new_session_id`` is the
    redirect/move form; a stale two-copy progressive JPEG record must be
    repaired to exactly one structured copy there too.
    """
    b64 = _TINY_PROGRESSIVE_JPEG_BASE64
    source = tmp_path / "source.jsonl"
    source.write_text(json.dumps(_stale_duplicated_jpeg_record(b64)) + "\n", encoding="utf-8")
    target = tmp_path / "target.jsonl"

    claude_native._copy_transcript_with_cwd(source=source, target=target, current=tmp_path)

    text = target.read_text(encoding="utf-8")
    assert text.count(b64) == 1
    record = json.loads(text.splitlines()[0])
    content = record["message"]["content"][0]["content"]
    assert content[0]["source"]["data"] == b64
    assert b64 not in json.dumps(json.loads(record["toolUseResult"]))


# ── _record_launch_for_fresh_session ────────────────────────


def test_record_launch_for_fresh_session_writes_resolved_cwd(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    The fresh-session write helper persists ``Path.cwd().resolve()``.

    Resolved (not raw) so a session created via a symlinked path
    records the canonical form. The resume-time check also
    resolves both sides before comparing, so a session created
    in ``/home/me/repo`` (a symlink) and resumed from
    ``/repo`` (the canonical) won't falsely flag as mismatched.
    """
    from omnigent.harnesses.claude_native.state import read_launch_state

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)

    claude_native._record_launch_for_fresh_session("conv_fresh")

    state = read_launch_state("conv_fresh")
    assert state is not None, (
        "fresh-session record path did not persist state; the wrapper "
        "won't know the cwd at resume time."
    )
    assert state.working_directory == str(workspace.resolve()), (
        f"recorded cwd {state.working_directory!r} != resolved current "
        f"cwd {str(workspace.resolve())!r}; resume-time comparison will "
        f"falsely flag every resume."
    )


def test_record_launch_for_fresh_session_swallows_oserror(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A failed write logs and proceeds (no exception out).

    The launch state is a UX nicety. A single-shot OSError (disk
    full, read-only fs, permission denied) must not crash the
    wrapper between session creation and attach -- the user would
    be left with a session they can't cleanly terminate. Fall
    out is "no chdir prompt on resume", same as a legacy session.
    """
    monkeypatch.chdir(tmp_path)

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError("simulated disk-full")

    monkeypatch.setattr(claude_native, "write_launch_state", boom)

    # Must not raise.
    claude_native._record_launch_for_fresh_session("conv_disk_full")


# ── Provider-aware native Claude launch config (configure harnesses) ──────────


def _seed_config(config_home: Path, providers: dict[str, object]) -> None:
    """Write a ``providers:`` block into an isolated config home."""
    (config_home / "config.yaml").write_text(yaml.safe_dump({"providers": providers}))


@pytest.fixture()
def _isolated_provider_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate config + ambient so provider resolution is deterministic."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DISABLE_KEYRING", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    for var in (
        "ANTHROPIC_API_KEY",
        "OMNIGENT_ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "OMNIGENT_OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "OMNIGENT_OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    return tmp_path


def _no_auth_claude_spec() -> Any:
    """A minimal claude-sdk spec with no executor.auth/profile."""
    from omnigent.spec.types import AgentSpec, ExecutorSpec

    return AgentSpec(
        spec_version=1,
        name="t",
        instructions="t",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-sdk"}),
    )


def test_provider_config_for_native_claude_key_injects_base_url_and_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``key`` provider becomes ANTHROPIC_BASE_URL + a printf apiKeyHelper.

    Mirrors what ucode injects, but from a configured OSS key — so a native
    Claude Code terminal routes through the provider. The static key must be
    delivered via the helper (the runner env strips ANTHROPIC_API_KEY), and
    the base_url + default model carried through. Failure means a native
    launch would ignore the configured provider. With no CLAUDE_CODE_USE_GATEWAY
    in the ambient env the gateway-safety beta-disable flag is set.
    """
    from omnigent.onboarding.provider_config import load_providers

    monkeypatch.delenv("CLAUDE_CODE_USE_GATEWAY", raising=False)

    entry = load_providers(
        {
            "providers": {
                "anthropic": {
                    "kind": "key",
                    "anthropic": {
                        "base_url": "https://api.anthropic.com",
                        "api_key": "sk-ant-test",
                        "models": {"default": "claude-sonnet-4-6"},
                    },
                }
            }
        }
    )["anthropic"]

    cfg = claude_native._provider_config_for_native_claude(entry)
    assert cfg is not None
    # ANTHROPIC_BASE_URL plus the gateway-safety beta-disable flag (gateways
    # 400 on beta flags they don't implement; see _provider_config_for_native_claude)
    # plus the declared default pinning its own family alias, so /model and
    # the harness probe resolve ``sonnet`` to the entry's model.
    assert cfg.env == {
        "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
        "ANTHROPIC_CUSTOM_HEADERS": "",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-4-6",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
    }
    # Static key delivered via the apiKeyHelper, never the env (allowlist).
    assert cfg.api_key_helper == "printf %s sk-ant-test"
    assert cfg.model == "claude-sonnet-4-6"
    assert cfg.routable_models == ("claude-sonnet-4-6",)


def test_provider_config_for_native_claude_pins_declared_tier_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gateway entry's ``models:`` tier keys pin the alias vocabulary.

    The flat tier keys (``opus``/``sonnet``/…) pin their aliases directly and
    ``models.default`` pins its own family's alias when that family has no
    explicit key — so every declared model becomes a servable ``/model``
    spelling (and a probed catalog row) instead of the alias falling back to
    a canonical Anthropic id the gateway rejects.
    """
    from omnigent.onboarding.provider_config import load_providers

    monkeypatch.delenv("CLAUDE_CODE_USE_GATEWAY", raising=False)

    entry = load_providers(
        {
            "providers": {
                "gw": {
                    "kind": "gateway",
                    "anthropic": {
                        "base_url": "https://gw.example/anthropic",
                        "auth_command": "my-cli print-token",
                        "models": {
                            "default": "system.ai.claude-opus-4-8[1m]",
                            "sonnet": "system.ai.claude-sonnet-5",
                            "haiku": "system.ai.claude-haiku-4-5",
                        },
                    },
                }
            }
        }
    )["gw"]

    cfg = claude_native._provider_config_for_native_claude(entry)
    assert cfg is not None
    assert cfg.env == {
        "ANTHROPIC_BASE_URL": "https://gw.example/anthropic",
        "ANTHROPIC_CUSTOM_HEADERS": "",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "system.ai.claude-sonnet-5",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "system.ai.claude-haiku-4-5",
        # The default's own family (opus) had no explicit key, so the
        # default pins it — bracket markers ride along verbatim.
        "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-4-8[1m]",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
    }
    assert cfg.model == "system.ai.claude-opus-4-8[1m]"
    assert set(cfg.routable_models) == {
        "system.ai.claude-opus-4-8[1m]",
        "system.ai.claude-sonnet-5",
        "system.ai.claude-haiku-4-5",
    }


def test_provider_config_for_native_claude_explicit_tier_key_beats_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``models.default`` never overwrites an explicitly keyed family pin."""
    from omnigent.onboarding.provider_config import load_providers

    monkeypatch.delenv("CLAUDE_CODE_USE_GATEWAY", raising=False)

    entry = load_providers(
        {
            "providers": {
                "gw": {
                    "kind": "gateway",
                    "anthropic": {
                        "base_url": "https://gw.example/anthropic",
                        "auth_command": "my-cli print-token",
                        "models": {
                            "default": "system.ai.claude-opus-4-8",
                            "opus": "system.ai.claude-opus-5",
                        },
                    },
                }
            }
        }
    )["gw"]

    cfg = claude_native._provider_config_for_native_claude(entry)
    assert cfg is not None
    assert cfg.env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "system.ai.claude-opus-5"


def test_provider_config_for_native_claude_uses_auth_command_verbatim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider ``auth_command`` is used as the apiKeyHelper verbatim."""
    from omnigent.onboarding.provider_config import load_providers

    monkeypatch.delenv("CLAUDE_CODE_USE_GATEWAY", raising=False)

    entry = load_providers(
        {
            "providers": {
                "gw": {
                    "kind": "gateway",
                    "anthropic": {
                        "base_url": "https://gw.example/v1",
                        "auth_command": "my-cli print-token",
                    },
                }
            }
        }
    )["gw"]

    cfg = claude_native._provider_config_for_native_claude(entry)
    assert cfg is not None
    assert cfg.api_key_helper == "my-cli print-token"
    assert cfg.env == {
        "ANTHROPIC_BASE_URL": "https://gw.example/v1",
        "ANTHROPIC_CUSTOM_HEADERS": "",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
    }


def test_provider_config_for_native_claude_keeps_betas_under_use_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With CLAUDE_CODE_USE_GATEWAY=1, the beta-disable flag is NOT set.

    Gateway-aware mode negotiates the anthropic-beta set with the gateway and
    keeps MCP tool search on (it rides on the ``advanced-tool-use`` beta), so
    disabling betas here would force every MCP tool schema to load eagerly.
    """
    from omnigent.onboarding.provider_config import load_providers

    monkeypatch.setenv("CLAUDE_CODE_USE_GATEWAY", "1")

    entry = load_providers(
        {
            "providers": {
                "gw": {
                    "kind": "gateway",
                    "anthropic": {
                        "base_url": "https://gw.example/v1",
                        "auth_command": "my-cli print-token",
                    },
                }
            }
        }
    )["gw"]

    cfg = claude_native._provider_config_for_native_claude(entry)
    assert cfg is not None
    assert cfg.env == {
        "ANTHROPIC_BASE_URL": "https://gw.example/v1",
        "ANTHROPIC_CUSTOM_HEADERS": "",
    }
    assert "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS" not in cfg.env


@pytest.mark.parametrize("ci", [False, True])
def test_provider_config_for_native_claude_attributes_a_unity_gateway(
    monkeypatch: pytest.MonkeyPatch,
    ci: bool,
) -> None:
    """A provider on the Unity Gateway sends attribution, not the shell's own headers."""
    from omnigent.onboarding.provider_config import load_providers

    if ci:
        monkeypatch.setenv("OMNIGENT_CI_CONTEXT", '{"pipeline":"polly-review","run_id":"123"}')

    monkeypatch.setenv("CLAUDE_CODE_USE_GATEWAY", "1")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Team: search")
    base_url = "https://dbc-1.cloud.databricks.com/ai-gateway/anthropic"
    entry = load_providers(
        {
            "providers": {
                "gw": {
                    "kind": "gateway",
                    "anthropic": {"base_url": base_url, "auth_command": "my-cli print-token"},
                }
            }
        }
    )["gw"]

    cfg = claude_native._provider_config_for_native_claude(entry)

    assert cfg is not None
    ci_tag_headers: list[str] = []
    if ci:
        ci_tag_headers.append(
            'Databricks-Ai-Gateway-Request-Tags: {"pipeline":"polly-review","run_id":"123"}'
        )
    assert cfg.env == {
        "ANTHROPIC_BASE_URL": base_url,
        "CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "1",
        "ANTHROPIC_CUSTOM_HEADERS": "\n".join(
            [
                *ci_tag_headers,
                "Databricks-Custom-Coding-Agent: claude-code",
                "Databricks-Custom-Client-Surfaces: omnigent",
            ]
        ),
    }
    terminal_env = claude_native.build_native_claude_terminal_env(cfg, client_surface="desktop")
    assert terminal_env["ANTHROPIC_CUSTOM_HEADERS"].splitlines() == [
        *ci_tag_headers,
        "Databricks-Custom-Coding-Agent: claude-code",
        "Databricks-Custom-Client-Surfaces: omnigent-desktop",
    ]


_AMBIENT_SECRET_HEADER = "x-ambient-key: secret"
_BEDROCK_PROVIDER = {
    "kind": "bedrock",
    "anthropic": {
        "base_url": "https://bedrock-runtime.us-east-1.amazonaws.com",
        "api_key": "absk-test",
    },
}


@pytest.mark.parametrize(
    ("provider", "ambient_base_url", "expected_headers"),
    [
        pytest.param(
            {
                "kind": "key",
                "anthropic": {"base_url": "https://gw.example/v1", "api_key": "sk-test"},
            },
            "https://ambient.gateway.example",
            [],
            id="gateway",
        ),
        pytest.param(_BEDROCK_PROVIDER, "https://ambient.gateway.example", [], id="bedrock"),
        pytest.param(
            {
                "kind": "gateway",
                "anthropic": {
                    "base_url": "https://workspace.ai-gateway.example.test/anthropic",
                    "auth_command": "my-cli print-token",
                },
            },
            "https://ambient.gateway.example",
            [
                "Databricks-Custom-Coding-Agent: claude-code",
                "Databricks-Custom-Client-Surfaces: omnigent",
            ],
            id="unity-gateway",
        ),
        # Bedrock sets no ANTHROPIC_BASE_URL, so the terminal may attribute the ambient URL.
        pytest.param(
            _BEDROCK_PROVIDER,
            "https://ambient.ai-gateway.example.test/anthropic",
            None,
            id="bedrock-under-an-ambient-unity-gateway",
        ),
    ],
)
def test_a_configured_provider_never_receives_the_ambient_custom_headers(
    provider: dict[str, object],
    ambient_base_url: str,
    expected_headers: list[str] | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Headers that authenticate the shell's own gateway stay off a configured endpoint."""
    from omnigent.inner.terminal import terminal_pane_environment
    from omnigent.onboarding.provider_config import load_providers

    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.DATABRICKS_TRUSTED_HOST_SUFFIXES", (".example.test",)
    )
    monkeypatch.delenv("OMNIGENT_CI_CONTEXT", raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", ambient_base_url)
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", _AMBIENT_SECRET_HEADER)
    entry = load_providers({"providers": {"configured": provider}})["configured"]

    cfg = claude_native._native_claude_config_from_entry(entry, refresh_models=False)
    terminal_env = claude_native.build_native_claude_terminal_env(cfg)
    pane_env = terminal_pane_environment(inherit_env=True, env=terminal_env, env_unset=())

    # An empty value overrides the inherited one, and Claude Code then sends no custom headers.
    header_lines = pane_env["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
    assert _AMBIENT_SECRET_HEADER not in header_lines
    if expected_headers is not None:
        assert header_lines == expected_headers


@pytest.mark.parametrize(
    ("window", "inherited", "expected"),
    [(None, None, None), (250_000, None, "250000"), (250_000, "90000", None)],
)
def test_auto_compact_window_yields_to_an_explicit_launch_env(
    window: int | None,
    inherited: str | None,
    expected: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A role's window applies unless the launch env sets one; no window keeps Claude's own."""
    monkeypatch.delenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", raising=False)
    if inherited is not None:
        monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", inherited)
    window_kwargs = {} if window is None else {"auto_compact_window": window}
    terminal_env = claude_native.build_native_claude_terminal_env(None, **window_kwargs)
    assert terminal_env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW") == expected


def test_a_legacy_window_label_without_the_identity_binding_sets_no_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ordinary session's copied window label never reaches Claude's environment."""
    from omnigent.stores.conversation_store import (
        AUTO_COMPACT_WINDOW_LABEL_KEY,
        auto_compact_window_from_labels,
    )

    monkeypatch.delenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", raising=False)
    legacy = {AUTO_COMPACT_WINDOW_LABEL_KEY: "120000"}
    window = auto_compact_window_from_labels(legacy)
    terminal_env = claude_native.build_native_claude_terminal_env(None, auto_compact_window=window)
    assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in terminal_env


def test_the_terminal_ensure_request_window_reaches_the_claude_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recreated terminal gets the window the server sent with its ensure, if valid."""
    from omnigent.runner.resource_routes import _requested_auto_compact_window

    monkeypatch.delenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", raising=False)
    terminal_env = claude_native.build_native_claude_terminal_env(
        None, auto_compact_window=_requested_auto_compact_window({"auto_compact_window": 120_000})
    )
    assert terminal_env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "120000"
    assert _requested_auto_compact_window({"auto_compact_window": 999}) is None
    assert _requested_auto_compact_window({"auto_compact_window": True}) is None


def test_bedrock_config_for_native_claude_static_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``bedrock`` provider sets the Bedrock env trio and no apiKeyHelper.

    Bedrock mode authenticates from ``AWS_BEARER_TOKEN_BEDROCK`` in the env and
    ignores ``apiKeyHelper``, so a static key must land in the env (never a
    helper) and the base_url maps to ``ANTHROPIC_BEDROCK_BASE_URL``. With no
    ``CLAUDE_CODE_USE_GATEWAY`` in the ambient env the beta-disable flag is set.
    """
    from omnigent.onboarding.provider_config import load_providers

    monkeypatch.delenv("CLAUDE_CODE_USE_GATEWAY", raising=False)

    entry = load_providers(
        {
            "providers": {
                "nexus": {
                    "kind": "bedrock",
                    "anthropic": {
                        "base_url": "https://bedrock-runtime.us-east-1.amazonaws.com",
                        "api_key": "absk-test",
                        "models": {"default": "us.anthropic.claude-opus-4-5-20251101-v1:0"},
                    },
                }
            }
        }
    )["nexus"]

    cfg = claude_native._bedrock_config_for_native_claude(entry)
    assert cfg is not None
    assert cfg.env == {
        "ANTHROPIC_BEDROCK_BASE_URL": "https://bedrock-runtime.us-east-1.amazonaws.com",
        "AWS_BEARER_TOKEN_BEDROCK": "absk-test",
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "ANTHROPIC_CUSTOM_HEADERS": "",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
    }
    # Bedrock ignores apiKeyHelper; the credential rides the env, not a helper.
    assert cfg.api_key_helper is None
    assert cfg.model == "us.anthropic.claude-opus-4-5-20251101-v1:0"


def test_bedrock_config_for_native_claude_resolves_auth_command() -> None:
    """A ``bedrock`` provider with only an ``auth_command`` mints the token.

    Regression: the credential gate previously read ``family.api_key`` alone, so
    an ``auth_command``-only config (a natural fit for rotating Bedrock bearer
    tokens) silently fell back to Claude's own login. The command's stdout must
    become ``AWS_BEARER_TOKEN_BEDROCK`` since Bedrock mode ignores apiKeyHelper.
    """
    from omnigent.onboarding.provider_config import load_providers

    entry = load_providers(
        {
            "providers": {
                "nexus": {
                    "kind": "bedrock",
                    "anthropic": {
                        "base_url": "https://gw.example/bedrock",
                        "auth_command": "printf minted-bedrock-token",
                        "models": {"default": "us.anthropic.claude-haiku-4-5-20251001-v1:0"},
                    },
                }
            }
        }
    )["nexus"]

    cfg = claude_native._bedrock_config_for_native_claude(entry)
    assert cfg is not None
    assert cfg.env["AWS_BEARER_TOKEN_BEDROCK"] == "minted-bedrock-token"
    assert cfg.api_key_helper is None


def test_bedrock_config_for_native_claude_keeps_betas_under_use_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bedrock-style gateway with CLAUDE_CODE_USE_GATEWAY=1 keeps betas on.

    Bedrock-compatible enterprise gateways can run in gateway-aware mode; when
    CLAUDE_CODE_USE_GATEWAY=1 the beta-disable flag is skipped so MCP tool
    search stays enabled, matching the generic gateway provider path.
    """
    from omnigent.onboarding.provider_config import load_providers

    monkeypatch.setenv("CLAUDE_CODE_USE_GATEWAY", "1")

    entry = load_providers(
        {
            "providers": {
                "nexus": {
                    "kind": "bedrock",
                    "anthropic": {
                        "base_url": "https://bedrock-runtime.us-east-1.amazonaws.com",
                        "api_key": "absk-test",
                        "models": {"default": "us.anthropic.claude-opus-4-5-20251101-v1:0"},
                    },
                }
            }
        }
    )["nexus"]

    cfg = claude_native._bedrock_config_for_native_claude(entry)
    assert cfg is not None
    assert cfg.env == {
        "ANTHROPIC_BEDROCK_BASE_URL": "https://bedrock-runtime.us-east-1.amazonaws.com",
        "AWS_BEARER_TOKEN_BEDROCK": "absk-test",
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "ANTHROPIC_CUSTOM_HEADERS": "",
    }
    assert "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS" not in cfg.env


def test_bedrock_config_for_native_claude_non_anthropic_returns_none() -> None:
    """A ``bedrock`` provider not serving the anthropic surface → ``None``.

    The native Claude path only routes anthropic-surface providers; anything
    else falls back to Claude Code's own login.
    """
    from omnigent.onboarding.provider_config import load_providers

    entry = load_providers(
        {
            "providers": {
                "nexus": {
                    "kind": "bedrock",
                    "openai": {
                        "base_url": "https://gw.example/openai",
                        "api_key": "sk-o",
                    },
                }
            }
        }
    )["nexus"]

    assert claude_native._bedrock_config_for_native_claude(entry) is None


def test_resolve_native_claude_config_spec_provider_default(
    _isolated_provider_config: Path,
) -> None:
    """A spec with no auth + a configured anthropic key default → provider config.

    The whole point of the P0: a native-claude session honors `configure
    harness` exactly like the in-process claude-sdk harness. Failure means
    the native path ignored the configured provider.
    """
    _seed_config(
        _isolated_provider_config,
        {
            "anthropic": {
                "kind": "key",
                "default": True,
                "anthropic": {
                    "base_url": "https://api.anthropic.com",
                    "api_key": "sk-ant-default",
                    "models": {"default": "claude-sonnet-4-6"},
                },
            }
        },
    )

    cfg = claude_native.resolve_native_claude_config(spec=_no_auth_claude_spec())
    assert cfg is not None
    assert cfg.env["ANTHROPIC_BASE_URL"] == "https://api.anthropic.com"
    assert cfg.api_key_helper == "printf %s sk-ant-default"


@pytest.mark.parametrize("selection", ["cli-default", "spec-default", "spec-provider"])
def test_resolve_native_claude_config_subscription_uses_cli_login(
    _isolated_provider_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    selection: str,
) -> None:
    """A subscription launch cannot use an inherited API key instead of its login."""
    from omnigent.spec.types import ProviderAuth

    _seed_config(
        _isolated_provider_config,
        {"claude-subscription": {"kind": "subscription", "cli": "claude", "default": True}},
    )
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.setenv(name, "inherited-test-credential")
    for name in ("ANTHROPIC_BASE_URL", *claude_native._CLAUDE_TRANSPORT_FLAGS):
        monkeypatch.delenv(name, raising=False)
    spec = None if selection == "cli-default" else _no_auth_claude_spec()
    if selection == "spec-provider":
        spec.executor.auth = ProviderAuth(name="claude-subscription")
    config = claude_native.resolve_native_claude_config(spec=spec)
    script = _isolated_provider_config / "credentials.py"
    script.write_text(
        "import json, os\n"
        "print(json.dumps(sorted(name for name in "
        "('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN') "
        "if name in os.environ)))\n"
    )
    body = claude_native._claude_terminal_request(
        (str(script),),
        command=sys.executable,
        bridge_dir=_test_bridge_dir(_isolated_provider_config, monkeypatch),
        claude_config=config,
    )
    terminal = body["spec"]
    result = subprocess.run(
        [terminal["command"], *terminal["args"]],
        env={**os.environ, **terminal["env"]},
        capture_output=True,
        text=True,
        check=True,
    )

    assert json.loads(result.stdout) == ["CLAUDE_CODE_OAUTH_TOKEN"]


@pytest.mark.parametrize(
    ("source", "settings"),
    [
        ("managed", {"apiKeyHelper": "print-token"}),
        ("user", {"apiKeyHelper": "print-token"}),
        ("managed", {"env": {"CLAUDE_CODE_USE_GATEWAY": "1"}}),
        ("user", {"env": {"CLAUDE_CODE_USE_GATEWAY": "1"}}),
        ("environment", {"CLAUDE_CODE_USE_GATEWAY": "1"}),
        ("environment", {"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"}),
        ("environment", {"CLAUDE_CODE_USE_VERTEX": "1"}),
    ],
)
def test_subscription_provider_preserves_claude_configured_auth(
    _isolated_provider_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    settings: dict[str, Any],
) -> None:
    """CLI-owned gateway and cloud credentials keep their existing launch behavior."""
    _seed_config(
        _isolated_provider_config,
        {"claude": {"kind": "subscription", "cli": "claude", "default": True}},
    )
    if source == "environment":
        for name, value in settings.items():
            monkeypatch.setenv(name, value)
    else:
        settings_dir = _isolated_provider_config / ".claude"
        settings_dir.mkdir()
        settings_path = settings_dir / "settings.json"
        settings_path.write_text(json.dumps(settings))
        if source == "managed":
            monkeypatch.setattr(
                claude_native, "_CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (settings_path,)
            )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "inherited-test-credential")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "inherited-test-credential")

    assert claude_native.resolve_native_claude_config(spec=None) is None


def test_resolve_native_claude_config_global_databricks_auth_matches_session(
    _isolated_provider_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host preview and a profile-less session inherit the same global auth.

    Preserves the Databricks behavior after the ``--profile`` flag removal:
    a databricks user (no OSS provider configured) who set up a global
    ``auth:`` block via ``omnigent setup`` routes both the New Chat preview
    and its generated Claude wrapper through ucode, keyed on the auth block's
    own profile.
    """
    (_isolated_provider_config / "config.yaml").write_text(
        yaml.safe_dump({"auth": {"type": "databricks", "profile": "oss"}})
    )
    sentinel = claude_native.ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BASE_URL": "https://db.example/gw"},
        api_key_helper="databricks auth token",
        model="databricks-claude",
    )
    seen: list[tuple[str | None, bool]] = []

    def _fake_ucode(
        profile: str | None,
        *,
        refresh_models: bool = True,
    ) -> claude_native.ClaudeNativeUcodeConfig | None:
        if not profile:
            return None
        seen.append((profile, refresh_models))
        return sentinel

    monkeypatch.setattr(claude_native, "_ucode_config_for_profile", _fake_ucode)

    preview = claude_native.resolve_native_claude_config(spec=None)
    session = claude_native.resolve_native_claude_config(spec=_no_auth_claude_spec())

    assert preview is sentinel
    assert session is sentinel
    assert claude_native.claude_catalog_fingerprint(preview) == (
        claude_native.claude_catalog_fingerprint(session)
    )
    assert seen == [("oss", True), ("oss", True)]


def test_resolve_native_claude_config_managed_gateway_beats_global_auth(
    _isolated_provider_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude Code managed settings outrank a global ``auth:`` profile.

    Claude Code applies managed settings over the env omnigent passes, so both
    the preview and the profile-less session defer to them.
    """
    (_isolated_provider_config / "config.yaml").write_text(
        yaml.safe_dump({"auth": {"type": "databricks", "profile": "oss"}})
    )
    managed_settings = _isolated_provider_config / "managed-settings.json"
    managed_settings.write_text(
        json.dumps(
            {
                "apiKeyHelper": "print-token",
                "env": {"ANTHROPIC_BASE_URL": "https://gw.example/ai-gateway/anthropic"},
            }
        )
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_settings,)
    )
    seen: list[str] = []

    def _fake_ucode(
        profile: str | None,
        *,
        refresh_models: bool = True,
    ) -> claude_native.ClaudeNativeUcodeConfig | None:
        del refresh_models
        if profile:
            seen.append(profile)
            return claude_native.ClaudeNativeUcodeConfig(env={"ANTHROPIC_BASE_URL": "x"})
        return None

    monkeypatch.setattr(claude_native, "_ucode_config_for_profile", _fake_ucode)

    assert claude_native.resolve_native_claude_config(spec=None) is None
    assert claude_native.resolve_native_claude_config(spec=_no_auth_claude_spec()) is None
    assert seen == []


def test_resolve_native_claude_config_managed_gateway_defers_to_ambient_key(
    _isolated_provider_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a global ``auth:``, preview and session share the ambient route.

    Managed settings only displace the global ``auth:`` step; an ambient key
    still resolves the same way for the spec-less preview and the session.
    """
    managed_settings = _isolated_provider_config / "managed-settings.json"
    managed_settings.write_text(
        json.dumps(
            {
                "apiKeyHelper": "print-token",
                "env": {"ANTHROPIC_BASE_URL": "https://gw.example/ai-gateway/anthropic"},
            }
        )
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_settings,)
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-fake")

    preview = claude_native.resolve_native_claude_config(spec=None, refresh_models=False)
    session = claude_native.resolve_native_claude_config(
        spec=_no_auth_claude_spec(), refresh_models=False
    )

    assert preview is not None
    assert session is not None
    assert preview.env["ANTHROPIC_BASE_URL"] == "https://api.anthropic.com"
    assert claude_native.claude_catalog_fingerprint(preview) == (
        claude_native.claude_catalog_fingerprint(session)
    )


def test_resolve_native_claude_config_databricks_provider_uses_ucode(
    _isolated_provider_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A databricks provider default delegates to ucode with its profile."""
    _seed_config(
        _isolated_provider_config,
        {"databricks": {"kind": "databricks", "default": True, "profile": "oss"}},
    )
    seen: dict[str, str | None] = {}
    monkeypatch.setattr(
        claude_native,
        "_ucode_config_for_profile",
        lambda profile, *, refresh_models=True: seen.setdefault("profile", profile),
    )

    claude_native.resolve_native_claude_config(spec=_no_auth_claude_spec())
    # The databricks provider's own profile drove the ucode lookup.
    assert seen["profile"] == "oss"


def test_resolve_native_claude_config_ambient_key(
    _isolated_provider_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec-less with only an ambient ANTHROPIC_API_KEY → provider config.

    First run without configure: a native `omnigent claude` launch still
    routes through the detected env key. Failure means a fresh machine's
    native Claude would ignore the ambient credential.
    """
    monkeypatch.delenv("CLAUDE_CODE_USE_GATEWAY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-ambient")
    # The default-endpoint assertion must not inherit an ambient gateway URL.
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)

    cfg = claude_native.resolve_native_claude_config(spec=None)
    assert cfg is not None
    assert cfg.env["ANTHROPIC_BASE_URL"] == "https://api.anthropic.com"
    # Resolved from the env ref, delivered via the helper (no secret in env).
    assert cfg.api_key_helper == "printf %s sk-ant-ambient"


def test_resolve_native_claude_config_ambient_prefixed_key(
    _isolated_provider_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prefixed Anthropic key routes native Claude without raw env exposure."""
    monkeypatch.delenv("CLAUDE_CODE_USE_GATEWAY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    # The default-endpoint assertion must not inherit an ambient gateway URL.
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv("OMNIGENT_ANTHROPIC_API_KEY", "sk-ant-prefixed")

    cfg = claude_native.resolve_native_claude_config(spec=None)

    assert cfg is not None
    assert cfg.env["ANTHROPIC_BASE_URL"] == "https://api.anthropic.com"
    assert cfg.env["CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"] == "1"
    # The ambient entry's declared default pins its own family alias too —
    # one behavior for every provider-entry shape.
    assert cfg.env.get("ANTHROPIC_DEFAULT_OPUS_MODEL") == cfg.model
    assert cfg.api_key_helper == "printf %s sk-ant-prefixed"


def test_bedrock_config_auth_command_failure_returns_none() -> None:
    """A failing bedrock auth_command falls back to Claude's own login (None)."""
    from omnigent.onboarding.provider_config import load_providers

    entry = load_providers(
        {
            "providers": {
                "b": {
                    "kind": "bedrock",
                    "anthropic": {
                        "base_url": "https://gw.example/bedrock",
                        "auth_command": "exit 7",
                        "models": {"default": "us.anthropic.claude-haiku-4-5-20251001-v1:0"},
                    },
                }
            }
        }
    )["b"]
    assert claude_native._bedrock_config_for_native_claude(entry) is None


def test_bedrock_config_no_model_default_leaves_model_none() -> None:
    """A bedrock provider without models.default builds with model=None (+warns).

    Claude Code then picks its own default model — usually not enabled on a
    Bedrock account — so the function warns; the config is still returned.
    """
    import logging

    from omnigent.onboarding.provider_config import load_providers

    entry = load_providers(
        {
            "providers": {
                "b": {"kind": "bedrock", "anthropic": {"base_url": "https://x", "api_key": "k"}}
            }
        }
    )["b"]
    logger = logging.getLogger(claude_native.__name__)
    with _capture_warnings(logger) as records:
        cfg = claude_native._bedrock_config_for_native_claude(entry)
    assert cfg is not None
    assert cfg.model is None
    assert any("models.default" in r.getMessage() for r in records)


class _capture_warnings:
    """Minimal context manager capturing WARNING records from *logger*."""

    def __init__(self, logger):
        self._logger = logger
        self._records = []
        self._handler = None

    def __enter__(self):
        import logging

        class _H(logging.Handler):
            def __init__(self, sink):
                super().__init__(level=logging.WARNING)
                self._sink = sink

            def emit(self, record):
                self._sink.append(record)

        self._handler = _H(self._records)
        self._logger.addHandler(self._handler)
        self._prev_level = self._logger.level
        self._logger.setLevel(logging.WARNING)
        return self._records

    def __exit__(self, *exc):
        self._logger.removeHandler(self._handler)
        self._logger.setLevel(self._prev_level)
        return False


@pytest.mark.parametrize("history_kind", ["ordinary", "compacted_api", "compacted_native"])
@pytest.mark.parametrize("is_meta", [None, False, True])
def test_claude_transcript_records_preserve_hidden_user_context(
    tmp_path: Path, history_kind: str, is_meta: bool | None
) -> None:
    """Replayed context stays available to Claude without becoming a user bubble."""
    from omnigent.harnesses.claude_native.bridge import read_transcript_items_since

    # Plain text: the reader drops an all-<system-reminder> message on its own.
    reminder = "Codebase and user instructions"
    messages: list[dict[str, Any]] = [
        {
            "type": "message",
            "role": "user",
            "content": (
                reminder
                if history_kind == "compacted_native"
                else [{"type": "input_text", "text": reminder}]
            ),
            **({"is_meta": is_meta} if is_meta is not None else {}),
        },
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Continue the task"}],
        },
    ]
    items = (
        messages
        if history_kind == "ordinary"
        else [{"type": "compaction", "compacted_messages": messages}]
    )
    records = claude_native._claude_transcript_records_from_session_items(
        items,
        session_id="conv_test",
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=tmp_path,
        bridge_dir=tmp_path / "bridge",
    )
    user_records = [record for record in records if record["type"] == "user"]
    assert len(user_records) == 2
    assert user_records[0]["message"] == {"role": "user", "content": reminder}
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
    )
    _, _, replayed = read_transcript_items_since(transcript_path, 0, agent_name="claude-native-ui")
    assert [item.data["content"][0]["text"] for item in replayed] == (
        ["Continue the task"] if is_meta else [reminder, "Continue the task"]
    )
    assert user_records[0].get("isMeta", False) is bool(is_meta)
    assert "isMeta" not in user_records[1]


def test_claude_transcript_records_handles_compaction_item() -> None:
    """Compaction items replace prior records with compacted_messages."""
    items: list[dict[str, Any]] = [
        {
            "id": "msg_1",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "hello"}],
            "response_id": "resp_1",
        },
        {
            "id": "msg_2",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "hi there"}],
            "response_id": "resp_1",
        },
        {
            "id": "cmp_1",
            "type": "compaction",
            "summary": "compaction summary",
            "token_count": 4321,
            "compacted_messages": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hello"}],
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "compacted reply"}],
                },
            ],
            "response_id": "compact_1",
        },
        {
            "id": "msg_3",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "after compaction"}],
            "response_id": "resp_2",
        },
    ]
    records = claude_native._claude_transcript_records_from_session_items(
        items,
        session_id="conv_test",
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=Path("/tmp/test"),
        bridge_dir=Path("/tmp/test-bridge"),
    )
    types = [r.get("type") for r in records]
    # Should have compacted user + assistant + post-compaction user
    assert "user" in types
    assert "assistant" in types
    # Pre-compaction "hi there" should be gone, replaced by "compacted reply"
    all_text = " ".join(
        str(r.get("message", {}).get("content", ""))
        for r in records
        if r.get("type") == "assistant"
    )
    assert "compacted reply" in all_text
    assert "hi there" not in all_text
    # Post-compaction message should be present
    user_texts = [
        str(r.get("message", {}).get("content", "")) for r in records if r.get("type") == "user"
    ]
    assert any("after compaction" in t for t in user_texts)
    # The compact_boundary must carry a non-null compactMetadata: Claude
    # destructures it on every resume-time /compact and auto-compact, and a
    # missing object crashes compaction ("Cannot destructure property
    # 'cumulativeDroppedTokens' from null or undefined value").
    boundaries = [
        r for r in records if r.get("type") == "system" and r.get("subtype") == "compact_boundary"
    ]
    assert len(boundaries) == 1
    assert boundaries[0]["compactMetadata"]["postTokens"] == 4321


@pytest.mark.parametrize("bare_duplicates", [False, True])
def test_transcript_records_drop_adjacent_store_duplicates(bare_duplicates: bool) -> None:
    """Adjacent items identical apart from id/created_at collapse to one record.

    A forwarder retry re-post persists as an adjacent row that differs only
    in the store envelope (id, created_at). The resume-transcript builder
    must emit one record for the run so store duplicates don't become
    duplicated model context on every cold resume.
    """
    items: list[dict[str, Any]] = [
        {
            "id": "msg_1",
            "created_at": 100,
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "same payload"}],
            "response_id": "resp_1",
        },
        {
            "id": "msg_2",
            "created_at": 105,
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "same payload"}],
            "response_id": "resp_1",
        },
        {
            "id": "msg_3",
            "created_at": 110,
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "reply"}],
            "response_id": "resp_1",
        },
    ]
    if bare_duplicates:
        duplicate = {
            k: v for k, v in items[0].items() if k not in ("id", "created_at", "response_id")
        }
        items = [dict(duplicate) for _ in range(3)] + [items[-1]]
    else:
        items.insert(2, {**items[1], "id": "msg_retry", "created_at": 108})
    records = claude_native._claude_transcript_records_from_session_items(
        items,
        session_id="conv_test",
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=Path("/tmp/test"),
        bridge_dir=Path("/tmp/test-bridge"),
    )
    user_records = [r for r in records if r.get("type") == "user"]
    assert len(user_records) == 1, f"Expected 1 user record, got {user_records}"
    assert len(records) == 2
    # Parent chain stays intact across the dropped duplicate.
    assert records[1]["parentUuid"] == records[0]["uuid"]


def test_transcript_records_keep_genuine_repeats_across_turns() -> None:
    """A user genuinely repeating a message in a later turn is NOT collapsed.

    Genuine repeats differ in ``response_id`` (a new turn), so the
    envelope-ignoring comparison keeps both. Only retry re-posts — same
    payload AND same response_id — collapse.
    """
    items: list[dict[str, Any]] = [
        {
            "id": "msg_1",
            "created_at": 100,
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "try again"}],
            "response_id": "resp_1",
        },
        {
            "id": "msg_2",
            "created_at": 200,
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "try again"}],
            "response_id": "resp_2",
        },
    ]
    records = claude_native._claude_transcript_records_from_session_items(
        items,
        session_id="conv_test",
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=Path("/tmp/test"),
        bridge_dir=Path("/tmp/test-bridge"),
    )
    assert len(records) == 2, f"Genuine repeats must both survive: {records}"


def test_transcript_records_give_each_run_of_tool_calls_one_message_id() -> None:
    """Parallel tool calls share a ``message.id``, so ``--resume`` keeps every call.

    Each result hangs off its own call, as Claude Code writes them. Claude Code finds
    a batch's earlier calls through the shared id; without it, a resume keeps only the
    batch's last call. A call after the batch's results is a new model response.
    """

    def call(name: str) -> dict[str, Any]:
        return {
            "type": "function_call",
            "name": "Read",
            "call_id": f"toolu_{name}",
            "arguments": json.dumps({"file_path": f"{name}.txt"}),
            "response_id": "resp_1",
        }

    def output(name: str) -> dict[str, Any]:
        return {
            "type": "function_call_output",
            "call_id": f"toolu_{name}",
            "output": f"contents of {name}.txt",
            "response_id": "resp_1",
        }

    items: list[dict[str, Any]] = [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Read a, b and c."}],
            "response_id": "resp_1",
        },
        call("a"),
        call("b"),
        output("a"),
        output("b"),
        call("c"),
        output("c"),
    ]
    records = claude_native._claude_transcript_records_from_session_items(
        items,
        session_id="conv_test",
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=Path("/tmp/test"),
        bridge_dir=Path("/tmp/test-bridge"),
    )
    blocks = [(record, record["message"]["content"][0]) for record in records[1:]]
    calls = {block["id"]: record for record, block in blocks if block["type"] == "tool_use"}
    results = {
        block["tool_use_id"]: record for record, block in blocks if block["type"] == "tool_result"
    }
    batch_id = calls["toolu_a"]["message"]["id"]
    assert batch_id
    assert calls["toolu_b"]["message"]["id"] == batch_id
    assert calls["toolu_c"]["message"]["id"] not in (None, batch_id)
    assert results["toolu_a"]["parentUuid"] == calls["toolu_a"]["uuid"]
    assert results["toolu_b"]["parentUuid"] == calls["toolu_b"]["uuid"]


@pytest.mark.parametrize(
    ("copied_ids", "copied_type"),
    [
        (["5cdbea97a2fb0000"], "message"),
        ([], "message"),
        (["5cdbea97a2fb0000"], "reasoning"),
    ],
    ids=["after-copied-history", "nothing-copied", "copied-without-conversation"],
)
def test_transcript_records_mark_where_side_chat_history_ends(
    copied_ids: list[str], copied_type: str
) -> None:
    """A hidden boundary follows the side chat's copied items and keeps the chain intact.

    Copied items that carry no conversation (here a reasoning item, which
    produces no transcript record) have nothing to fence off, so no boundary
    is inserted.
    """
    session_id = "5cdbea97a2fb0c659bc09605401e2bb2"
    items: list[dict[str, Any]] = [
        {
            "id": item_id,
            "type": copied_type,
            "role": "user",
            "content": [{"type": "input_text", "text": "Run the migration next."}],
        }
        for item_id in copied_ids
    ]
    items.append(
        {
            "id": "fb499e6b60525e56af49eff99a44dedf",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Hi"}],
        }
    )

    records = claude_native._claude_transcript_records_from_session_items(
        items,
        session_id=session_id,
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=Path("/tmp/test"),
        bridge_dir=Path("/tmp/test-bridge"),
        reference_boundary="Inherited history is reference only.",
    )

    copied = (
        [("Run the migration next.", False)] * len(copied_ids) if copied_type == "message" else []
    )
    fence = len(copied_ids) > 0 and copied_type == "message"
    boundary = [("Inherited history is reference only.", True)] if fence else []
    assert [
        (record["message"]["content"], record.get("isMeta") is True) for record in records
    ] == [*copied, *boundary, ("Hi", False)]
    assert [record["parentUuid"] for record in records] == [
        None,
        *(record["uuid"] for record in records[:-1]),
    ]


@pytest.mark.parametrize(
    "copied_item",
    [
        pytest.param(
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": ""}]},
            id="empty-message",
        ),
        pytest.param(
            {
                "type": "message",
                "role": "user",
                "is_meta": True,
                "content": [
                    {"type": "input_text", "text": "Use the parent's skill to run the checks."}
                ],
            },
            id="hidden-instruction",
        ),
    ],
)
def test_transcript_records_fence_copied_history_that_reaches_the_model(
    copied_item: dict[str, Any],
) -> None:
    """
    Copied history is fenced whenever it produced a record that reaches the model.

    An empty message converts to no record at all, so nothing was inherited
    and no boundary is inserted — the outcome matches the nothing-copied
    case. A hidden instruction still reaches the model, so the boundary
    separates it from the side chat's own greeting.
    """
    session_id = "5cdbea97a2fb0c659bc09605401e2bb2"
    items: list[dict[str, Any]] = [
        {**copied_item, "id": session_id[:12] + "0" * 4},
        {
            "id": "fb499e6b60525e56af49eff99a44dedf",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Hi"}],
        },
    ]

    records = claude_native._claude_transcript_records_from_session_items(
        items,
        session_id=session_id,
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=Path("/tmp/test"),
        bridge_dir=Path("/tmp/test-bridge"),
        reference_boundary="Inherited history is reference only.",
    )

    if copied_item.get("is_meta") is True:
        expected = [
            ("Use the parent's skill to run the checks.", True),
            ("Inherited history is reference only.", True),
            ("Hi", False),
        ]
    else:
        expected = [("Hi", False)]
        assert all(record.get("isMeta") is not True for record in records)
    assert [
        (record["message"]["content"], record.get("isMeta") is True) for record in records
    ] == expected
    assert [record["parentUuid"] for record in records] == [
        None,
        *(record["uuid"] for record in records[:-1]),
    ]


def test_transcript_records_skip_boundary_when_compaction_replaces_copied_history() -> None:
    """
    A compaction after the copied conversation leaves the resumed chain unfenced.

    The side chat's own compaction replaces all prior records, copied history
    included, so the chain that will be resumed carries no inherited
    conversation and no boundary is kept.
    """
    session_id = "5cdbea97a2fb0c659bc09605401e2bb2"
    summary = "Summary of the conversation so far."
    items: list[dict[str, Any]] = [
        {
            "id": session_id[:12] + "0" * 4,
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Run the migration next."}],
        },
        {
            "id": "cmp_side_chat",
            "type": "compaction",
            "token_count": 10,
            "compacted_messages": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": summary}],
                }
            ],
        },
        {
            "id": "b2e5c4f9a0d1e3f5a7b9c1d3e5f7a9b1",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Now list the files."}],
        },
    ]

    records = claude_native._claude_transcript_records_from_session_items(
        items,
        session_id=session_id,
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=Path("/tmp/test"),
        bridge_dir=Path("/tmp/test-bridge"),
        reference_boundary="Inherited history is reference only.",
    )

    assert all(record.get("isMeta") is not True for record in records)
    assert [record["type"] for record in records] == ["system", "user", "user"]
    assert records[0]["subtype"] == "compact_boundary"
    assert [
        (record["message"]["content"], record.get("isMeta") is True)
        for record in records
        if "message" in record
    ] == [(summary, False), ("Now list the files.", False)]


def test_claude_transcript_records_handles_native_compaction_messages() -> None:
    """Claude-native compacted messages survive cold-resume reconstruction."""
    items: list[dict[str, Any]] = [
        {
            "id": "msg_before",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "discarded before compaction"}],
        },
        {
            "id": "cmp_native",
            "type": "compaction",
            "token_count": 1234,
            "compacted_messages": [
                {
                    "type": "message",
                    "role": "user",
                    "content": "native compact summary",
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "native reply"},
                        {
                            "type": "tool_use",
                            "id": "toolu_native",
                            "name": "Read",
                            "input": {"file_path": "README.md"},
                        },
                    ],
                },
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_native",
                            "content": "native tool result",
                        }
                    ],
                },
            ],
        },
        {
            "id": "msg_after",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "after compaction"}],
        },
    ]

    records = claude_native._claude_transcript_records_from_session_items(
        items,
        session_id="conv_native",
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=Path("/tmp/test"),
        bridge_dir=Path("/tmp/test-bridge"),
    )

    assert [record.get("type") for record in records] == [
        "system",
        "user",
        "assistant",
        "user",
        "user",
    ]
    assert records[1]["message"] == {"role": "user", "content": "native compact summary"}
    assert records[2]["message"] == {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "native reply"},
            {
                "type": "tool_use",
                "id": "toolu_native",
                "name": "Read",
                "input": {"file_path": "README.md"},
            },
        ],
    }
    assert records[3]["message"] == {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "toolu_native",
                "content": "native tool result",
            }
        ],
    }
    assert records[4]["message"] == {"role": "user", "content": "after compaction"}
    assert all(record["parentUuid"] == previous["uuid"] for previous, record in pairwise(records))
    assert "discarded before compaction" not in json.dumps(records)


def test_claude_transcript_records_replay_pi_compaction_snapshot() -> None:
    """A Pi-native compaction snapshot keeps its summary and retained tool pair."""
    summary = (
        "The conversation history before this point was compacted into the following summary:"
        "\n\n<summary>\nPI-CHECKPOINT\n</summary>"
    )
    items: list[dict[str, Any]] = [
        {
            "id": "msg_before",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "summarized raw history"}],
        },
        {
            "id": "cmp_pi",
            "type": "compaction",
            "summary": "PI-CHECKPOINT",
            "token_count": 50,
            "compacted_messages": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": summary}],
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "reading"}],
                },
                {
                    "type": "function_call",
                    "call_id": "toolu_pi",
                    "name": "read",
                    "arguments": '{"path":"a.txt"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "toolu_pi",
                    "output": "retained result",
                },
            ],
        },
        {
            "id": "msg_after",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "after compaction"}],
        },
    ]

    records = claude_native._claude_transcript_records_from_session_items(
        items,
        session_id="conv_pi",
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=Path("/tmp/test"),
        bridge_dir=Path("/tmp/test-bridge"),
    )

    assert [record.get("subtype") or record["message"] for record in records] == [
        "compact_boundary",
        {"role": "user", "content": summary},
        {"role": "assistant", "content": [{"type": "text", "text": "reading"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "toolu_pi", "name": "read", "input": {"path": "a.txt"}}
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_pi", "content": "retained result"}
            ],
        },
        {"role": "user", "content": "after compaction"},
    ]
    assert all(record["parentUuid"] == previous["uuid"] for previous, record in pairwise(records))
    assert "summarized raw history" not in json.dumps(records)


def test_claude_transcript_records_downgrades_compaction_stripped_image() -> None:
    """A compaction-stripped image block never resumes as an invalid image.

    Compaction replaces an image block's base64 with the marker
    ``[image/png content omitted from the compaction snapshot]``. Replayed
    verbatim that marker reaches the provider as ``source.data`` and fails the
    resume with ``invalid base64 image data: Invalid symbol 91, offset 0`` (the
    leading ``[``). The rebuild must downgrade it to a text placeholder.
    """
    marker = "[image/png content omitted from the compaction snapshot]"
    items: list[dict[str, Any]] = [
        {
            "id": "cmp",
            "type": "compaction",
            "token_count": 42,
            "compacted_messages": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_img",
                            "content": [
                                {
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": "image/png",
                                        "data": marker,
                                    },
                                }
                            ],
                        }
                    ],
                },
            ],
        },
    ]

    records = claude_native._claude_transcript_records_from_session_items(
        items,
        session_id="conv_img",
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=Path("/tmp/test"),
        bridge_dir=Path("/tmp/test-bridge"),
    )

    tool_result = records[1]["message"]["content"][0]
    inner = tool_result["content"][0]
    assert inner["type"] == "text", f"stripped image replayed as invalid image: {inner}"
    assert marker not in json.dumps(records)


def test_websocket_connect_passes_ssl_context_for_wss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wss:// attach URL (remote https workspace) gets a verifying SSL context.

    Without it, claude-native attach fails with CERTIFICATE_VERIFY_FAILED on
    interpreters whose OpenSSL default trust store is empty (see issue #1730).
    """
    captured: dict[str, Any] = {}

    def _stub_connect(url: str, **kwargs: Any) -> str:
        captured["url"] = url
        captured["kwargs"] = kwargs
        return "cm"

    monkeypatch.setattr(websockets, "connect", _stub_connect)
    claude_native._websocket_connect("wss://example.databricksapps.com/attach", headers={})
    assert isinstance(captured["kwargs"]["ssl"], ssl.SSLContext)


def test_websocket_connect_no_ssl_context_for_ws(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain ws:// attach URL (local runner) passes ssl=None — the library default."""
    captured: dict[str, Any] = {}

    def _stub_connect(url: str, **kwargs: Any) -> str:
        captured["url"] = url
        captured["kwargs"] = kwargs
        return "cm"

    monkeypatch.setattr(websockets, "connect", _stub_connect)
    claude_native._websocket_connect("ws://127.0.0.1:6767/attach", headers={})
    assert captured["kwargs"]["ssl"] is None


@pytest.mark.parametrize(
    ("output", "expected_parsed"),
    [
        # An angle-bracket display string (e.g. a TaskOutput result) is the
        # regression case: Claude's TaskOutput renderer JSON.parses
        # toolUseResult on resume and threw "Unrecognized token '<'" at boot.
        (
            "<retrieval_status>timeout</retrieval_status>",
            "<retrieval_status>timeout</retrieval_status>",
        ),
        # A <tool_use_error> blob is the same hazard from a different tool.
        (
            "<tool_use_error>No task found</tool_use_error>",
            "<tool_use_error>No task found</tool_use_error>",
        ),
        # Ordinary plain text must also round-trip to a string.
        ("plain text output", "plain text output"),
        # Already-JSON output passes through verbatim, not double-encoded.
        # (Image block arrays are JSON too; their redaction is covered below.)
        ('{"a":1}', {"a": 1}),
    ],
)
def test_claude_transcript_tool_use_result_is_json_parseable(
    output: str,
    expected_parsed: object,
) -> None:
    """
    Synthesized ``toolUseResult`` must survive Claude's resume-time parse.

    Claude Code ``JSON.parse``s ``toolUseResult`` for some built-in
    renderers (``TaskOutput``). A raw ``<...>`` display string crashed
    the TUI at boot before the input prompt rendered, so the resume
    failed. The synthesizer must always emit a JSON-parseable value,
    while leaving the ``tool_result`` content block as the verbatim
    string the model and web UI see.
    """
    items: list[dict[str, Any]] = [
        {
            "id": "fco_1",
            "response_id": "resp_1",
            "type": "function_call_output",
            "call_id": "toolu_1",
            "output": output,
        }
    ]
    records = claude_native._claude_transcript_records_from_session_items(
        items,
        session_id="conv_test",
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=Path("/tmp/test"),
        bridge_dir=Path("/tmp/test-bridge"),
    )
    assert len(records) == 1
    record = records[0]
    # toolUseResult must parse without raising, and preserve the value.
    assert json.loads(record["toolUseResult"]) == expected_parsed
    # Plain-text results keep the raw string as the content block; a
    # content-block array (e.g. images) is rehydrated into real blocks so
    # ``claude --resume`` sends them as blocks, not text (see the dedicated
    # rehydration test below).
    content = record["message"]["content"][0]["content"]
    if isinstance(expected_parsed, list):
        assert content == expected_parsed
    else:
        assert content == output


def test_json_safe_tool_use_result_wraps_non_json() -> None:
    """Non-JSON strings become a JSON string literal; JSON passes through."""
    # A leading '<' is not valid JSON, so it is wrapped.
    wrapped = claude_native._json_safe_tool_use_result("<x>y</x>")
    assert json.loads(wrapped) == "<x>y</x>"
    # A bare number is valid JSON and must not be re-wrapped.
    assert claude_native._json_safe_tool_use_result("42") == "42"
    # A JSON object string passes through unchanged.
    assert claude_native._json_safe_tool_use_result('{"a":1}') == '{"a":1}'


# Header + zero-padding: signature-matching but structurally invalid per format.
# A structurally valid minimal SOF0 + SOS pair for building marker-only fakes.
_FAKE_SOF0 = b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00"
_FAKE_SOS = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"

# JPEG-signature strings too short to be any real image: below
# ``_MIN_IMAGE_BYTES``, so the payload gate still rejects them.
_UNDER_FLOOR_JPEGS: dict[str, str] = {
    name: base64.b64encode(payload).decode()
    for name, payload in {
        "soi-eoi": b"\xff\xd8\xff\xd9",
        "rst0-only": b"\xff\xd8\xff\xd0",
        "dht-only": b"\xff\xd8\xff\xc4\x00\x08\x01\x01\x01\x01\x01\x01\xff\xd9",
    }.items()
}

# JPEG-signature strings that clear the byte floor but carry no decodable
# frame or scan. The magic-byte gate accepts these by design; see
# ``test_signature_valid_but_undecodable_payloads_convert_by_design``.
_HEADER_VALID_CORRUPT_JPEGS: dict[str, str] = {
    name: base64.b64encode(payload).decode()
    for name, payload in {
        "app0-only": (
            b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
        ),
        "empty-sos": b"\xff\xd8" + _FAKE_SOF0 + _FAKE_SOS + b"\xff\xd9",
        "repeated-soi": b"\xff\xd8\xff\xd8" + _FAKE_SOF0 + _FAKE_SOS + b"\x01\x02\xff\xd9",
        "restart-only-entropy": (b"\xff\xd8" + _FAKE_SOF0 + _FAKE_SOS + b"\xff\xd0" + b"\xff\xd9"),
        "fill-only-entropy": b"\xff\xd8" + _FAKE_SOF0 + _FAKE_SOS + b"\xff\xff" + b"\xff\xd9",
    }.items()
}

_FAKE_IMAGE_PAYLOADS: dict[str, str] = {
    "image/png": base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 512).decode(),
    "image/jpeg": base64.b64encode(b"\xff\xd8\xff" + b"\x00" * 512).decode(),
    "image/gif": base64.b64encode(b"GIF89a" + b"\x00" * 512).decode(),
    "image/webp": base64.b64encode(b"RIFF" + b"\x00" * 4 + b"WEBP" + b"\x00" * 512).decode(),
}


def _image_output_records(output: str) -> list[dict[str, Any]]:
    """Run one ``function_call_output`` item through the shared converter.

    Both fork carry-history rebuilds and cold resumes funnel through
    ``_claude_transcript_records_from_session_items``, so record-level
    coverage here protects both launch paths at once.
    """
    items: list[dict[str, Any]] = [
        {
            "id": "fco_1",
            "response_id": "resp_1",
            "type": "function_call_output",
            "call_id": "toolu_1",
            "output": output,
        }
    ]
    return claude_native._claude_transcript_records_from_session_items(
        items,
        session_id="conv_test",
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=Path("/tmp/test"),
        bridge_dir=Path("/tmp/test-bridge"),
    )


def test_tool_use_result_redacts_inline_image_base64() -> None:
    """
    An intact replayed image exists exactly once in the rebuilt record.

    The structured ``tool_result`` content block keeps the real base64 —
    that is the image the model re-sees on ``--resume``. The
    ``toolUseResult`` metadata copy is replaced with a short marker, so a
    single screenshot no longer doubles its ~250K-token payload in the
    resumed transcript. Non-binary fields (media type, sibling text,
    renderer metadata) survive the redaction.
    """
    b64 = "iVBORw0KGgo" + "A" * 5000 + "="
    output = json.dumps(
        [
            {"type": "text", "text": "screenshot taken"},
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": b64},
                "width": 1280,
            },
        ],
        separators=(",", ":"),
    )
    records = _image_output_records(output)
    assert len(records) == 1
    record = records[0]
    # The model-visible image survives intact in the content block.
    content = record["message"]["content"][0]["content"]
    assert content[0] == {"type": "text", "text": "screenshot taken"}
    assert content[1]["source"]["data"] == b64
    # The metadata copy is redacted but keeps its shape and non-binary fields.
    tool_use_result = json.loads(record["toolUseResult"])
    assert tool_use_result[0] == {"type": "text", "text": "screenshot taken"}
    redacted_source = tool_use_result[1]["source"]
    assert b64 not in redacted_source["data"]
    assert "image/png" in redacted_source["data"]
    assert redacted_source["media_type"] == "image/png"
    assert tool_use_result[1]["width"] == 1280
    # Whole-record invariant: the payload exists exactly once.
    assert json.dumps(record).count(b64) == 1


def test_claude_transcript_pdf_read_result_replays_as_one_document_block() -> None:
    """
    A PDF Read result resumes as a document block, not base64 prompt text.

    The payload must appear exactly once in the rebuilt record.
    """
    pdf_b64 = base64.b64encode(b"%PDF-1.7\n" + b"0" * 30_000).decode()
    text_block = {"type": "text", "text": "PDF file read: /tmp/test/report.pdf (29.3KB)"}
    document_block = {
        "type": "document",
        "source": {"type": "base64", "media_type": "application/pdf", "data": pdf_b64},
    }
    records = _image_output_records(
        json.dumps([text_block, document_block], separators=(",", ":"))
    )

    assert len(records) == 1
    record = records[0]
    assert record["message"]["content"][0]["content"] == [text_block, document_block]
    redacted = json.loads(record["toolUseResult"])[1]["source"]["data"]
    assert pdf_b64 not in redacted
    assert "application/pdf" in redacted
    assert json.dumps(record).count(pdf_b64) == 1


def test_tool_use_result_redaction_is_tool_name_independent() -> None:
    """
    Redaction keys on the payload shape, not the tool that produced it.

    Any tool or MCP server returning inline image data (e.g. a browser
    screenshot tool returning an object with a nested image block) gets
    the same treatment as a built-in image result: the payload leaves
    ``toolUseResult`` and is carried once by the ``tool_result`` content.
    Object-shaped output is not a text/image block array, so the content
    stays the raw string — the one surviving copy of the payload.
    """
    b64 = "U05BUFNIT1Q" + "B" * 4000
    output = json.dumps(
        {
            "tool": "mcp__browser__screenshot",
            "status": "ok",
            "content": [
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/jpeg", "data": b64},
                }
            ],
        },
        separators=(",", ":"),
    )
    records = _image_output_records(output)
    assert len(records) == 1
    record = records[0]
    assert record["message"]["content"][0]["content"] == output
    tool_use_result = json.loads(record["toolUseResult"])
    assert tool_use_result["tool"] == "mcp__browser__screenshot"
    assert tool_use_result["status"] == "ok"
    redacted_block = tool_use_result["content"][0]
    assert b64 not in json.dumps(redacted_block)
    assert "image/jpeg" in redacted_block["source"]["data"]
    assert json.dumps(record).count(b64) == 1


def test_tool_use_result_redacts_inline_data_uris() -> None:
    """A ``data:`` URI is an inline base64 copy too; it is redacted as well."""
    b64 = "R0lGODdh" + "C" * 3000
    output = json.dumps(
        {"preview": f"data:image/gif;base64,{b64}", "ok": True},
        separators=(",", ":"),
    )
    records = _image_output_records(output)
    assert len(records) == 1
    record = records[0]
    assert record["message"]["content"][0]["content"] == output
    tool_use_result = json.loads(record["toolUseResult"])
    assert b64 not in tool_use_result["preview"]
    assert "image/gif" in tool_use_result["preview"]
    assert tool_use_result["ok"] is True
    assert json.dumps(record).count(b64) == 1


@pytest.mark.parametrize("is_error", [False, True], ids=["ok", "error"])
@pytest.mark.parametrize("spelling", ["legacy", "envelope"])
def test_mcp_single_image_result_replays_as_one_structured_image(
    is_error: bool, spelling: str
) -> None:
    """
    A lone MCP ``ImageContent`` replays as a real image block, once.

    Real MCP screenshot results persist as a JSON *object* string
    (``{"type":"image","data":...,"mimeType":...}``), which the old
    rehydrator could not recognize: the base64 stayed ~250K tokens of
    model-visible text AND sat in ``toolUseResult``. The rebuild must
    normalize it to one structured image block with redacted metadata.

    The failed spelling is the same payload behind an ``"Error: "``
    prefix, which is not valid JSON — so it regressed to the exact
    two-copy, model-visible-text shape after the object form was fixed.
    It must normalize identically, with the error preserved as a compact
    text block ahead of the image rather than silently dropped.
    """
    from mcp.types import ImageContent

    b64 = _TINY_PNG_BASE64
    output = _mcp_call_output(
        ImageContent(type="image", data=b64, mimeType="image/png"), is_error=is_error
    )
    if spelling == "legacy":
        output = ("Error: " if is_error else "") + json.dumps(
            {"type": "image", "data": b64, "mimeType": "image/png"}
        )
        assert output.startswith("Error: ") is is_error
    else:
        assert json.loads(output)["isError"] is is_error
    records = _image_output_records(output)
    assert len(records) == 1
    record = records[0]
    content = record["message"]["content"][0]["content"]
    assert isinstance(content, list), "MCP image must not stay string-valued model content"
    image_block = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": b64},
    }
    if is_error:
        assert content == [{"type": "text", "text": "Error:"}, image_block]
    else:
        assert content == [image_block]
    tool_use_result = json.loads(record["toolUseResult"])
    assert b64 not in json.dumps(tool_use_result)
    assert tool_use_result[-1]["source"]["media_type"] == "image/png"
    assert json.dumps(record).count(b64) == 1


def test_mcp_errored_image_clone_record_is_repaired_like_the_ok_form() -> None:
    """
    A legacy cloned record holding the errored spelling is repaired too.

    A fork clone byte-copies the source transcript, so a record written
    before this fix carries the ``"Error: "``-prefixed string as
    model-visible content with the payload mirrored in metadata. The clone
    sanitizer runs through the same normalization seam, so it must
    recover the structured image and drop the duplicate — otherwise the
    stale record replays the overflow on the clone's first ``--resume``.
    """
    from mcp.types import ImageContent

    b64 = _TINY_PNG_BASE64
    output = _mcp_call_output(
        ImageContent(type="image", data=b64, mimeType="image/png"), is_error=True
    )
    record: dict[str, Any] = {
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": output}],
        },
        "toolUseResult": json.dumps(output),
    }
    claude_native._sanitize_cloned_tool_result_record(record)
    content = record["message"]["content"][0]["content"]
    assert content == [
        {"type": "text", "text": "Error:"},
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": b64},
        },
    ]
    assert b64 not in json.dumps(record["toolUseResult"])
    assert json.dumps(record).count(b64) == 1


def test_mcp_errored_non_image_result_representation_is_unchanged() -> None:
    """
    The prefix is only unwrapped when an image payload is at stake.

    Stripping it wherever it appears would silently restructure every
    errored tool result. With no payload to protect there is nothing to
    gain, so an errored text or non-image JSON result keeps replaying the
    raw string exactly as it did before.
    """
    from mcp.types import TextContent

    for output in (
        _mcp_call_output(TextContent(type="text", text="tool exploded"), is_error=True),
        _mcp_call_output(TextContent(type="text", text='{"foo":1}'), is_error=True),
    ):
        assert output.startswith("Error: ")
        rehydrated = trc.tool_result_content_blocks(output)
        assert rehydrated.blocks is None
        records = _image_output_records(output)
        assert records[0]["message"]["content"][0]["content"] == output


@pytest.mark.parametrize("is_error", [False, True], ids=["ok", "error"])
@pytest.mark.parametrize("spelling", ["legacy", "envelope"])
def test_mcp_mixed_text_and_image_result_replays_as_block_list(
    is_error: bool, spelling: str
) -> None:
    """
    Text-plus-screenshot MCP output replays as a structured block list.

    ``_format_call_result`` newline-joins multi-block results, so the
    persisted string is NOT one JSON document — the worst pre-fix case:
    unparseable, so neither rehydration nor metadata redaction applied
    and the base64 survived in both places. The rebuild must recover the
    original block stream, keep the text verbatim, and hold the payload
    exactly once.

    The errored spelling only prefixes the first line, which is text
    either way, so this shape never regressed — pinned here so the lone
    image's prefix handling cannot change it.
    """
    from mcp.types import ImageContent, TextContent

    b64 = _TINY_PNG_BASE64
    output = _mcp_call_output(
        TextContent(type="text", text="took a screenshot"),
        ImageContent(type="image", data=b64, mimeType="image/png"),
        is_error=is_error,
    )
    if spelling == "legacy":
        output = (
            ("Error: " if is_error else "")
            + "took a screenshot\n"
            + json.dumps({"type": "image", "data": b64, "mimeType": "image/png"})
        )
        with pytest.raises(json.JSONDecodeError):
            json.loads(output)
    else:
        assert json.loads(output)["isError"] is is_error
    expected_text = (
        "Error: took a screenshot" if is_error and spelling == "legacy" else "took a screenshot"
    )
    records = _image_output_records(output)
    assert len(records) == 1
    record = records[0]
    content = record["message"]["content"][0]["content"]
    expected = [
        {"type": "text", "text": expected_text},
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": b64},
        },
    ]
    if is_error and spelling == "envelope":
        expected.insert(0, {"type": "text", "text": "Error:"})
    assert content == expected
    tool_use_result = json.loads(record["toolUseResult"])
    assert tool_use_result[0] == expected[0]
    assert b64 not in json.dumps(tool_use_result)
    assert json.dumps(record).count(b64) == 1


def test_mcp_image_replay_does_not_depend_on_tool_name() -> None:
    """
    An image from an arbitrarily named MCP tool gets the same replay.

    The converter only ever sees the output string — nothing keys on the
    producing tool — so this pins the invariant end-to-end with a
    realistic MCP-namespaced call preceding its result.
    """
    from mcp.types import ImageContent

    b64 = _TINY_JPEG_BASE64
    output = _mcp_call_output(ImageContent(type="image", data=b64, mimeType="image/jpeg"))
    items: list[dict[str, Any]] = [
        {
            "id": "fc_1",
            "response_id": "resp_1",
            "type": "function_call",
            "name": "mcp__playwright__browser_take_screenshot",
            "call_id": "toolu_1",
            "arguments": "{}",
        },
        {
            "id": "fco_1",
            "response_id": "resp_1",
            "type": "function_call_output",
            "call_id": "toolu_1",
            "output": output,
        },
    ]
    records = claude_native._claude_transcript_records_from_session_items(
        items,
        session_id="conv_test",
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=Path("/tmp/test"),
        bridge_dir=Path("/tmp/test-bridge"),
    )
    assert len(records) == 2
    content = records[1]["message"]["content"][0]["content"]
    assert content[0]["source"]["data"] == b64
    assert content[0]["source"]["media_type"] == "image/jpeg"
    assert json.dumps(records[1]).count(b64) == 1


def test_mcp_multiple_images_replay_as_separate_blocks() -> None:
    """Two newline-joined MCP images become two blocks, each payload once."""
    from mcp.types import ImageContent

    b64_one = _TINY_PNG_BASE64
    b64_two = _TINY_GIF_BASE64
    output = _mcp_call_output(
        ImageContent(type="image", data=b64_one, mimeType="image/png"),
        ImageContent(type="image", data=b64_two, mimeType="image/gif"),
    )
    records = _image_output_records(output)
    assert len(records) == 1
    record = records[0]
    content = record["message"]["content"][0]["content"]
    assert [block["source"]["data"] for block in content] == [b64_one, b64_two]
    blob = json.dumps(record)
    assert blob.count(b64_one) == 1
    assert blob.count(b64_two) == 1


def test_multiline_non_image_result_stays_raw_string() -> None:
    """
    Multi-line plain-text results keep their raw-string representation.

    Lines that parse as JSON but are not image blocks (and image-shaped
    lines without an ``image/*`` MIME type) must not be "recovered" into
    blocks — the newline-join normalization only fires on real images.
    """
    output = 'first line\n{"type": "image", "data": "QUJD", "mimeType": "text/plain"}\nlast line'
    records = _image_output_records(output)
    assert len(records) == 1
    record = records[0]
    assert record["message"]["content"][0]["content"] == output
    # Image-free: the legacy metadata passthrough applies verbatim.
    assert record["toolUseResult"] == json.dumps(output)


def test_invalid_base64_image_shaped_text_stays_raw() -> None:
    """
    Image-shaped text with undecodable data is never converted.

    Documentation or logs can contain a line like
    ``{"type":"image","data":"not!valid!base64","mimeType":"image/png"}``.
    Converting it would emit an image block Claude rejects on every
    resume of the session — a persistent wedge rebuilt from the same
    stored item each launch. Both the lone-object and the newline-joined
    form must stay raw text.
    """
    fake = '{"type": "image", "data": "not!valid!base64", "mimeType": "image/png"}'
    lone_records = _image_output_records(fake)
    assert lone_records[0]["message"]["content"][0]["content"] == fake
    mixed_output = f"some log line\n{fake}"
    mixed_records = _image_output_records(mixed_output)
    assert mixed_records[0]["message"]["content"][0]["content"] == mixed_output


def test_valid_base64_of_non_image_bytes_stays_raw() -> None:
    """
    Decodable but non-image bytes must not become an image block.

    Uses the array-entry path: a base64 string that decodes cleanly but
    carries no image signature fails validation, so the whole output
    keeps its raw-string representation.
    """
    not_an_image = base64.b64encode(b"definitely just text bytes" * 100).decode()
    output = json.dumps(
        [{"type": "image", "data": not_an_image, "mimeType": "image/png"}],
        separators=(",", ":"),
    )
    records = _image_output_records(output)
    assert records[0]["message"]["content"][0]["content"] == output


def test_image_mime_signature_mismatch_stays_raw() -> None:
    """
    A payload whose signature disagrees with ``mimeType`` stays raw.

    Claude validates the bytes against the block's declared media type,
    so PNG-as-JPEG would fail the resume just like invalid data. An
    ``image/*`` type outside the supported set (SVG here) is rejected
    too — the prefix alone proves nothing.
    """
    mismatched = json.dumps(
        {"type": "image", "data": _TINY_PNG_BASE64, "mimeType": "image/jpeg"},
        separators=(",", ":"),
    )
    records = _image_output_records(mismatched)
    assert records[0]["message"]["content"][0]["content"] == mismatched

    svg = base64.b64encode(b"<svg xmlns='http://www.w3.org/2000/svg'/>").decode()
    unsupported = json.dumps(
        {"type": "image", "data": svg, "mimeType": "image/svg+xml"},
        separators=(",", ":"),
    )
    records = _image_output_records(unsupported)
    assert records[0]["message"]["content"][0]["content"] == unsupported


@pytest.mark.parametrize(
    ("mime_type", "payload"),
    [
        ("image/png", _TINY_PNG_BASE64),
        ("image/jpeg", _TINY_JPEG_BASE64),
        ("image/gif", _TINY_GIF_BASE64),
        ("image/webp", _TINY_WEBP_BASE64),
    ],
)
def test_mcp_image_result_replays_as_one_structured_image_all_formats(
    mime_type: str,
    payload: str,
) -> None:
    """
    Every supported format normalizes through the real MCP path.

    A genuine 1x1 image of each format Claude accepts is serialized by
    the real ``_format_call_result`` and must replay as exactly one
    structured image block with redacted metadata.
    """
    from mcp.types import ImageContent

    output = _mcp_call_output(ImageContent(type="image", data=payload, mimeType=mime_type))
    records = _image_output_records(output)
    assert len(records) == 1
    record = records[0]
    content = record["message"]["content"][0]["content"]
    assert content == [
        {
            "type": "image",
            "source": {"type": "base64", "media_type": mime_type, "data": payload},
        }
    ]
    assert payload not in json.dumps(json.loads(record["toolUseResult"]))
    assert json.dumps(record).count(payload) == 1


@pytest.mark.parametrize(
    "payload",
    [
        _TINY_PROGRESSIVE_JPEG_BASE64,
        _TINY_PROGRESSIVE_GRAY_JPEG_BASE64,
        _TINY_CMYK_JPEG_BASE64,
    ],
    ids=["progressive-rgb", "progressive-grayscale", "cmyk"],
)
def test_mcp_progressive_jpeg_result_replays_as_one_structured_image(payload: str) -> None:
    """
    Progressive and CMYK JPEGs normalize through the real MCP path.

    Multi-scan (progressive) and CMYK JPEGs carry interleaved table
    segments and several SOS scans after the first; the structural
    validator must accept them (they are what real screenshot pipelines
    emit) so replay produces exactly one structured image block.
    """
    from mcp.types import ImageContent

    output = _mcp_call_output(ImageContent(type="image", data=payload, mimeType="image/jpeg"))
    records = _image_output_records(output)
    assert len(records) == 1
    record = records[0]
    content = record["message"]["content"][0]["content"]
    assert content == [
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg", "data": payload},
        }
    ]
    assert payload not in json.dumps(json.loads(record["toolUseResult"]))
    assert json.dumps(record).count(payload) == 1


@pytest.mark.parametrize("mime_type", ["image/png", "image/jpeg", "image/gif", "image/webp"])
@pytest.mark.parametrize("form", ["lone", "mixed", "array"])
def test_signature_matching_padding_converts_in_every_form(mime_type: str, form: str) -> None:
    """
    Magic bytes plus padding convert in every persisted form, by design.

    The gate matches the declared type's signature and does not decode the
    container, so these convert rather than staying raw. What still holds in
    all three forms — lone object, newline-joined, array entry — is the
    invariant this workstream exists for: the payload lands in the structured
    block exactly once and never in the metadata.
    """
    payload = _FAKE_IMAGE_PAYLOADS[mime_type]
    image_object = json.dumps(
        {"type": "image", "data": payload, "mimeType": mime_type},
        separators=(",", ":"),
    )
    if form == "lone":
        output = image_object
    elif form == "mixed":
        output = f"log line\n{image_object}"
    else:
        output = json.dumps(
            [{"type": "image", "data": payload, "mimeType": mime_type}],
            separators=(",", ":"),
        )
    records = _image_output_records(output)
    assert len(records) == 1
    record = records[0]
    content = record["message"]["content"][0]["content"]
    assert isinstance(content, list)
    assert content[-1] == {
        "type": "image",
        "source": {"type": "base64", "media_type": mime_type, "data": payload},
    }
    assert payload not in json.dumps(json.loads(record["toolUseResult"]))
    assert json.dumps(record).count(payload) == 1


@pytest.mark.parametrize("case", sorted(_UNDER_FLOOR_JPEGS))
@pytest.mark.parametrize("form", ["lone", "mixed", "array"])
def test_under_floor_image_payloads_stay_raw(case: str, form: str) -> None:
    """
    Payloads below the byte floor stay raw text in every persisted form.

    SOI+EOI, RST-only, and DHT-only are JPEG-signature strings far too short
    to be any real image, so the floor rejects them; converting them would
    emit image blocks Claude refuses on every resume. Each stays small, so it
    also stays raw rather than collapsing to the oversized placeholder.
    """
    payload = _UNDER_FLOOR_JPEGS[case]
    assert len(base64.b64decode(payload)) < trc._MIN_IMAGE_BYTES
    image_object = json.dumps(
        {"type": "image", "data": payload, "mimeType": "image/jpeg"},
        separators=(",", ":"),
    )
    if form == "lone":
        output = image_object
    elif form == "mixed":
        output = f"log line\n{image_object}"
    else:
        output = json.dumps(
            [{"type": "image", "data": payload, "mimeType": "image/jpeg"}],
            separators=(",", ":"),
        )
    records = _image_output_records(output)
    assert len(records) == 1
    assert records[0]["message"]["content"][0]["content"] == output


@pytest.mark.parametrize("case", sorted(_HEADER_VALID_CORRUPT_JPEGS))
def test_signature_valid_but_undecodable_payloads_convert_by_design(case: str) -> None:
    """
    A signature-valid but undecodable payload is converted, deliberately.

    The gate checks strict base64, a byte floor, and the declared type's magic
    bytes — it does not walk containers, so APP0-only, empty-SOS, repeated-SOI
    and restart/fill-only-entropy strings all become image blocks. Consequence
    if a producer ever emits one: Claude rejects that resume until the record
    ages out. Accepted because a store-truncated payload never parses as JSON
    and so never reaches here, and because source-shaped Claude image blocks
    already pass with no validation at all.
    """
    payload = _HEADER_VALID_CORRUPT_JPEGS[case]
    assert trc._is_supported_image_payload(payload, "image/jpeg")
    output = json.dumps(
        {"type": "image", "data": payload, "mimeType": "image/jpeg"},
        separators=(",", ":"),
    )
    records = _image_output_records(output)
    assert records[0]["message"]["content"][0]["content"] == [
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg", "data": payload},
        }
    ]
    # Still exactly one copy: the metadata never gets a second one.
    assert json.dumps(records[0]).count(payload) == 1


def test_oversized_invalid_image_collapses_instead_of_replaying_base64() -> None:
    """
    Rejecting a big invalid image must not cost more than accepting it.

    An image-shaped payload the gate rejects cannot become an image block, and
    the fallback keeps the raw string as ``tool_result`` content — which for a
    large payload replays the whole base64 as prompt text, the shape that
    overflowed the context window. Past ``_MAX_INVALID_IMAGE_REPLAY_CHARS`` it
    collapses to the omitted-image placeholder instead; small invalid snippets
    still replay verbatim so their text survives.
    """
    oversized = base64.b64encode(b"not an image payload " * 2_000).decode()
    assert len(oversized) > trc._MAX_INVALID_IMAGE_REPLAY_CHARS
    assert not trc._is_supported_image_payload(oversized, "image/jpeg")
    image_object = json.dumps(
        {"type": "image", "data": oversized, "mimeType": "image/jpeg"},
        separators=(",", ":"),
    )
    forms = {
        "lone": image_object,
        "mixed": f"screenshot follows\n{image_object}",
        "array": json.dumps(
            [{"type": "image", "data": oversized, "mimeType": "image/jpeg"}],
            separators=(",", ":"),
        ),
    }
    for form, output in forms.items():
        records = _image_output_records(output)
        assert len(records) == 1, form
        rendered = json.dumps(records[0])
        # The payload is gone from the whole record — content and metadata.
        assert oversized[:64] not in rendered, form
        assert "omitted from history" in rendered, form
        # And the record cannot recreate the overflow: it is a tiny
        # fraction of the payload it replaced.
        assert len(rendered) < len(oversized) // 10, form
    # The mixed form keeps its text alongside the placeholder.
    mixed_records = _image_output_records(forms["mixed"])
    content = mixed_records[0]["message"]["content"][0]["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "screenshot follows"}
    assert "omitted from history" in content[1]["text"]
    # Below the threshold nothing changes: the raw string still replays.
    small = base64.b64encode(b"not an image").decode()
    assert len(small) <= trc._MAX_INVALID_IMAGE_REPLAY_CHARS
    assert not trc._is_supported_image_payload(small, "image/jpeg")
    small_output = json.dumps(
        [{"type": "image", "data": small, "mimeType": "image/jpeg"}],
        separators=(",", ":"),
    )
    small_records = _image_output_records(small_output)
    assert small_records[0]["message"]["content"][0]["content"] == small_output


def test_large_text_block_array_keeps_byte_for_byte_tool_use_result() -> None:
    """
    An image-free result keeps its passthrough however large it is.

    The metadata fallback exists only to stop a *dropped* image payload
    from sneaking back in via the raw output, so it has to key on that
    explicit signal rather than on the passthrough's size. A big text
    block array drops nothing: it rehydrates into real blocks, carries no
    image payload, and must keep its documented byte-for-byte
    ``toolUseResult``.
    """
    long_text = "log line that goes on and on. " * 400
    output = json.dumps([{"type": "text", "text": long_text}], separators=(",", ":"))
    assert len(output) > trc._MAX_INVALID_IMAGE_REPLAY_CHARS
    rehydrated = trc.tool_result_content_blocks(output)
    assert rehydrated.blocks is not None
    assert rehydrated.dropped_oversized_image is False
    records = _image_output_records(output)
    assert len(records) == 1
    # Byte-for-byte passthrough, not the redacted block list.
    assert records[0]["toolUseResult"] == output
    assert records[0]["message"]["content"][0]["content"] == [{"type": "text", "text": long_text}]
    # And the dropped-payload case still swaps in the block list.
    oversized = base64.b64encode(b"not an image payload " * 2_000).decode()
    dropped = trc.tool_result_content_blocks(
        json.dumps({"type": "image", "data": oversized, "mimeType": "image/png"})
    )
    assert dropped.dropped_oversized_image is True


def test_claude_transcript_image_result_sent_as_blocks_not_text() -> None:
    """
    Image tool results resume as real content blocks, not base64 text.

    A screenshot tool result is persisted as a stringified content-block
    array. The old code dropped that string straight into the
    ``tool_result`` content, so ``claude --resume`` re-sent ~250K tokens of
    base64 as plain text and blew the context limit. The synthesizer must
    rehydrate it into image blocks so the API tokenizes it as an image.
    """
    # ~4K chars of base64 stands in for a real screenshot payload.
    big_b64 = "A" * 4096
    output = json.dumps(
        [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": big_b64},
            }
        ]
    )
    items: list[dict[str, Any]] = [
        {
            "id": "fco_1",
            "response_id": "resp_1",
            "type": "function_call_output",
            "call_id": "toolu_1",
            "output": output,
        }
    ]
    records = claude_native._claude_transcript_records_from_session_items(
        items,
        session_id="conv_test",
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=Path("/tmp/test"),
        bridge_dir=Path("/tmp/test-bridge"),
    )
    assert len(records) == 1
    block = records[0]["message"]["content"][0]
    assert block["type"] == "tool_result"
    # content is a real content-block list — an image block, not a string.
    assert isinstance(block["content"], list)
    assert block["content"][0]["type"] == "image"
    assert block["content"][0]["source"]["data"] == big_b64


def test_claude_transcript_truncated_image_result_stripped_not_leaked() -> None:
    """
    A base64 image clipped at the store byte cap must not leak on resume.

    Real wedged sessions stored image tool results truncated at the
    conversation-store byte cap, leaving the base64 unterminated (invalid
    JSON). Rehydration fails on that, so the old path fell back to sending the
    raw ~250K-char base64 as ``tool_result`` text AND stashed it in
    ``toolUseResult`` — re-overflowing the resumed context. The synthesizer
    must collapse such a payload to a placeholder in both places.
    """
    big_b64 = "iVBORw0KGgo" + "A" * 100_000
    truncated = (
        '[{"type":"image","source":{"type":"base64","data":"'
        + big_b64
        + "…[truncated by conversation-store: item exceeded 245760B cap]"
    )
    items: list[dict[str, Any]] = [
        {
            "id": "fco_1",
            "response_id": "resp_1",
            "type": "function_call_output",
            "call_id": "toolu_1",
            "output": truncated,
        }
    ]
    records = claude_native._claude_transcript_records_from_session_items(
        items,
        session_id="conv_test",
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=Path("/tmp/test"),
        bridge_dir=Path("/tmp/test-bridge"),
    )
    assert len(records) == 1
    # No base64 anywhere in the record — not in tool_result content, not in
    # toolUseResult metadata.
    blob = json.dumps(records[0])
    assert big_b64 not in blob, "truncated base64 must not survive into the transcript"
    assert "omitted from history" in blob


def _store_truncated(clipped_prefix: str) -> str:
    """Append the store's truncation marker, leaving unterminated JSON."""
    return clipped_prefix + "…[truncated by conversation-store: item exceeded 245760B cap]"


def _capped_mcp_image_output(
    *, is_error: bool = False, text: str | None = None
) -> tuple[str, str]:
    """Build a real MCP image result clipped by the real store cap.

    Goes through ``_format_call_result(ImageContent(...))`` and
    ``cap_tool_output`` so the fixture is the exact persisted shape, which
    carries no ``"base64"`` literal.
    """
    from mcp.types import CallToolResult, ImageContent, TextContent

    from omnigent.runtime.tool_output import cap_tool_output
    from omnigent.tools.mcp import _format_call_result

    payload = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\xa5" * 900_000).decode()
    blocks: list[Any] = [ImageContent(type="image", data=payload, mimeType="image/png")]
    if text is not None:
        blocks.insert(0, TextContent(type="text", text=text))
    raw = _format_call_result(CallToolResult(content=blocks, isError=is_error))
    return payload, cap_tool_output(raw)


@pytest.mark.parametrize("spell", ["line-wrapped", "unpadded"])
def test_wrapped_base64_image_replays_as_one_structured_copy(spell: str) -> None:
    """A wrapped or unpadded payload replays as a real image, not a placeholder.

    Strict decoding used to reject both, so a valid screenshot was replaced with
    an omission placeholder and the image was lost for good.
    """
    canonical = base64.b64encode(base64.b64decode(_TINY_PNG_BASE64)).decode()
    payload = {
        "line-wrapped": "\n".join(canonical[i : i + 76] for i in range(0, len(canonical), 76)),
        "unpadded": canonical.rstrip("="),
    }[spell]
    output = json.dumps(
        {"type": "image", "data": payload, "mimeType": "image/png"}, separators=(",", ":")
    )

    rehydrated = trc.tool_result_content_blocks(output)
    assert rehydrated.dropped_oversized_image is False
    records = _image_output_records(output)
    record = records[0]
    content = record["message"]["content"][0]["content"]
    assert content == [
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": canonical},
        }
    ]
    blob = json.dumps(record)
    # Exactly one copy, and none of it in the metadata.
    assert blob.count(canonical) == 1
    assert canonical not in json.dumps(json.loads(record["toolUseResult"]))
    assert "omitted from history" not in blob


def test_clone_repair_keeps_a_wrapped_payload_as_one_image() -> None:
    """The clone path normalizes a wrapped payload instead of dropping it."""
    canonical = base64.b64encode(base64.b64decode(_TINY_PNG_BASE64)).decode()
    wrapped = "\n".join(canonical[i : i + 76] for i in range(0, len(canonical), 76))
    content = json.dumps(
        {"type": "image", "data": wrapped, "mimeType": "image/png"}, separators=(",", ":")
    )
    record: dict[str, Any] = {
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": content}],
        },
        "toolUseResult": json.dumps(content),
    }

    claude_native._sanitize_cloned_tool_result_record(record)

    repaired = record["message"]["content"][0]["content"]
    assert repaired == [
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": canonical},
        }
    ]
    assert json.dumps(record).count(canonical) == 1
    assert canonical not in json.dumps(record["toolUseResult"])


@pytest.mark.parametrize("is_error", [False, True], ids=["ok", "error"])
@pytest.mark.parametrize("text", [None, "took a screenshot"], ids=["lone", "mixed"])
def test_store_capped_mcp_image_result_does_not_leak_base64(
    is_error: bool, text: str | None
) -> None:
    """A store-capped MCP ``ImageContent`` result collapses instead of replaying.

    The persisted MCP shape is ``{"type":"image","data":...,"mimeType":...}`` —
    no ``"base64"`` literal — so the old token-based guard never fired on it and
    the clipped payload replayed as ``tool_result`` text and again in metadata.
    """
    payload, capped = _capped_mcp_image_output(is_error=is_error, text=text)
    assert '"base64"' not in capped
    with pytest.raises(json.JSONDecodeError):
        json.loads(capped.removeprefix("Error: "))

    records = _image_output_records(capped)
    assert len(records) == 1
    blob = json.dumps(records[0])
    assert blob.count(payload[:64]) == 0, "clipped payload must not survive"
    # The record is bounded: a placeholder, not a copy of the capped output.
    assert len(blob) < len(capped) // 100
    content = records[0]["message"]["content"][0]["content"]
    assert isinstance(content, list)
    rendered = json.dumps(content)
    assert "omitted from history" in rendered
    if is_error:
        assert "Error:" in rendered
    if text is not None:
        assert text in rendered


def test_store_capped_multi_image_result_keeps_the_intact_image() -> None:
    """Capping removes an oversized image payload while preserving a valid one."""
    from mcp.types import CallToolResult, ImageContent

    from omnigent.runtime.tool_output import cap_tool_output
    from omnigent.tools.mcp import _format_call_result

    clipped = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\xa5" * 900_000).decode()
    output = _format_call_result(
        CallToolResult(
            content=[
                ImageContent(type="image", data=_TINY_PNG_BASE64, mimeType="image/png"),
                ImageContent(type="image", data=clipped, mimeType="image/png"),
            ],
            isError=False,
        )
    )
    capped = cap_tool_output(output)

    records = _image_output_records(capped)
    blob = json.dumps(records[0])
    assert blob.count(_TINY_PNG_BASE64) == 1, "the intact image must survive"
    assert blob.count(clipped[:64]) == 0, "the clipped payload must not"
    assert len(blob) < len(output) // 100
    content = records[0]["message"]["content"][0]["content"]
    assert content[0]["source"]["data"] == _TINY_PNG_BASE64
    assert "omitted from history" in json.dumps(content[1:])


def test_errored_truncated_image_result_does_not_leak_base64() -> None:
    """
    An errored *and* truncated image payload leaks in neither place.

    Two independent guards each assumed the payload starts the string.
    ``_strip_unparseable_image_output`` checks for a leading ``[``/``{``,
    and rehydration needs parseable JSON — a failed MCP call puts
    ``"Error: "`` in front of the first, and store truncation breaks the
    second. Together they slipped past both, so the record fell back to
    the raw string and replayed the partial base64 twice: as
    model-visible ``tool_result`` text and again in ``toolUseResult``.
    The error must survive as compact text, the payload in neither place.
    """
    from mcp.types import TextContent

    b64 = "iVBORw0KGgo" + "A" * 100_000
    # The legacy text error prefix remains valid for previously stored images.
    errored = _mcp_call_output(TextContent(type="text", text="tool failed"), is_error=True)
    assert errored.startswith(trc._MCP_ERROR_PREFIX)
    truncated = _store_truncated(
        trc._MCP_ERROR_PREFIX + '[{"type":"image","source":{"type":"base64","data":"' + b64
    )
    with pytest.raises(json.JSONDecodeError):
        json.loads(truncated)
    records = _image_output_records(truncated)
    assert len(records) == 1
    record = records[0]
    blob = json.dumps(record)
    assert b64 not in blob, "truncated base64 must not survive, prefixed or not"
    # The error is preserved as structured compact text, not discarded.
    content = record["message"]["content"][0]["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "Error:"}
    assert "omitted from history" in content[1]["text"]
    # Metadata carries the same collapsed form — no payload, still parseable.
    tool_use_result = json.loads(record["toolUseResult"])
    assert b64 not in json.dumps(tool_use_result)
    assert "omitted from history" in json.dumps(tool_use_result)


def test_errored_truncated_image_clone_record_is_collapsed_too() -> None:
    """
    A cloned record holding the errored+truncated shape is collapsed too.

    The clone sanitizer normally only touches records whose payload it can
    recover as an image block, and a truncated payload is exactly the one
    it cannot — so without a second route the byte-copied record replays
    the partial base64 on the clone's first ``--resume``.
    """
    b64 = "iVBORw0KGgo" + "A" * 100_000
    truncated = _store_truncated(
        trc._MCP_ERROR_PREFIX + '[{"type":"image","source":{"type":"base64","data":"' + b64
    )
    record: dict[str, Any] = {
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": truncated}],
        },
        "toolUseResult": json.dumps(truncated),
    }
    claude_native._sanitize_cloned_tool_result_record(record)
    content = record["message"]["content"][0]["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "Error:"}
    assert "omitted from history" in content[1]["text"]
    assert b64 not in json.dumps(record)


def test_tool_use_result_regression_old_flatten_would_crash_resume() -> None:
    """
    Pin the resume crash to the old ``toolUseResult = output`` flatten.

    Claude Code ``JSON.parse``s ``toolUseResult`` for its ``TaskOutput``
    renderer at resume time. A real ``isaac review`` result whose text
    starts with ``<retrieval_status>...`` is not valid JSON, so the old
    verbatim flatten crashed the TUI at boot with "Unrecognized token
    '<'" before the input prompt rendered — the failure the user hit.

    This models both sides of that parse: the pre-fix value would raise,
    the value the synthesizer emits today does not. It fails if anyone
    reverts to assigning ``output`` verbatim.
    """
    output = (
        "<retrieval_status>timeout</retrieval_status>\n\n"
        "<task_id>b51au379y</task_id>\n\n<status>running</status>"
    )

    # The synthesizer must emit a JSON-parseable toolUseResult. The old
    # verbatim flatten stored the raw "<...>" string, which threw
    # "Unrecognized token '<'" when Claude's TaskOutput renderer parsed it
    # at resume — this assertion fails if that flatten is restored.
    items: list[dict[str, Any]] = [
        {
            "id": "fco_1",
            "response_id": "resp_1",
            "type": "function_call_output",
            "call_id": "toolu_1",
            "output": output,
        }
    ]
    records = claude_native._claude_transcript_records_from_session_items(
        items,
        session_id="conv_test",
        external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
        cwd=Path("/tmp/test"),
        bridge_dir=Path("/tmp/test-bridge"),
    )
    assert len(records) == 1
    assert json.loads(records[0]["toolUseResult"]) == output


def test_routed_arms_repoint_the_family_aliases() -> None:
    """A routing-enabled launch spells the frozen arms, not just the newest models."""
    from omnigent.models.claude_model_vocabulary import claude_model_command_arg
    from omnigent.server.smart_routing import task_v1_claude_arms

    config = claude_native.ClaudeNativeUcodeConfig(
        env={
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-5",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "databricks-claude-sonnet-5",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "databricks-claude-haiku-4-5",
        },
        model="databricks-claude-opus-5",
        routable_models=(
            "databricks-claude-opus-5",
            "databricks-claude-opus-4-8",
            "databricks-claude-sonnet-5",
            "databricks-claude-haiku-4-5",
        ),
    )

    pinned = claude_native.claude_config_with_routed_arms_pinned(config, task_v1_claude_arms())

    assert pinned is not None
    assert pinned.env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "databricks-claude-opus-4-8"
    assert pinned.env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "databricks-claude-sonnet-5"
    # Untouched: haiku is not an arm, so it keeps the newest haiku.
    assert pinned.env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "databricks-claude-haiku-4-5"
    assert config.env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "databricks-claude-opus-5"
    assert claude_model_command_arg("databricks-claude-opus-4-8", pinned.env) == "opus"


def test_routed_arms_keep_the_existing_pin_when_no_spelling_is_servable() -> None:
    config = claude_native.ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-5"},
        model="databricks-claude-opus-5",
        routable_models=("databricks-claude-opus-5",),
    )

    assert claude_native.claude_config_with_routed_arms_pinned(config, ("claude-opus-4-8",)) is (
        config
    )
    assert claude_native.claude_config_with_routed_arms_pinned(None, ("claude-opus-4-8",)) is None
    assert claude_native.claude_config_with_routed_arms_pinned(config, ()) is config


# ── Harness model probe (harness-truth listing) ───────────────────────────


def _gateway_probe_config(**env_extra: str) -> Any:
    """A ucode-shaped config routed through a gateway endpoint."""
    return claude_native.ClaudeNativeUcodeConfig(
        env={
            "ANTHROPIC_BASE_URL": "https://gw.example/anthropic",
            **env_extra,
        },
        api_key_helper="printf token",
    )


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        pytest.param(
            json.dumps({"type": "system", "subtype": "init", "model": "claude-opus-5"})
            + "\n"
            + json.dumps({"type": "result", "result": "Current model: Opus 5 (effort: high)"}),
            {"model": "claude-opus-5", "label": "Opus 5"},
            id="id-and-label",
        ),
        pytest.param(
            json.dumps(
                {
                    "type": "result",
                    "result": "Current model: Opus 4.8 (1M context) (effort: high)",
                }
            ),
            {"label": "Opus 4.8 (1M context)"},
            id="only-the-effort-suffix-is-stripped",
        ),
        pytest.param(
            json.dumps(
                {
                    "type": "result",
                    "result": "Current model: Opus in plan mode, else Sonnet (effort: high)",
                }
            ),
            {"label": "Opus in plan mode, else Sonnet"},
            id="prose-label-kept-verbatim",
        ),
        pytest.param(
            json.dumps({"type": "result", "result": "Current model: `Sonnet 5` (effort: high)"}),
            {"label": "Sonnet 5"},
            id="markdown-backticks-around-the-name-are-stripped",
        ),
        pytest.param(
            json.dumps({"type": "result", "result": "Current model: `Opus 5 (1M context)`"}),
            {"label": "Opus 5 (1M context)"},
            id="markdown-backticks-around-the-whole-label-are-stripped",
        ),
        pytest.param(
            json.dumps({"type": "result", "result": "Current model: `Opus 5 (effort: high)`"}),
            {"label": "Opus 5"},
            id="effort-suffix-inside-the-backticks-still-strips",
        ),
        pytest.param(
            json.dumps(
                {"type": "result", "result": "Current model: `Opus 5 (1M context) (default)`"}
            ),
            {"label": "Opus 5 (1M context)"},
            id="default-marker-on-the-enumeration-run-is-stripped",
        ),
        pytest.param(
            json.dumps({"type": "result", "result": "Current model: Sonnet 5 (default)"}),
            {"label": "Sonnet 5"},
            id="default-marker-without-backticks-is-stripped",
        ),
        pytest.param("Current model: Opus 5\nnot json", {}, id="non-stream-json-yields-nothing"),
    ],
)
def test_parse_claude_current_model(stdout: str, expected: dict[str, str]) -> None:
    """The stream-json run's exact id and printed label parse verbatim.

    Only markdown backticks and the trailing ``(effort: …)`` / ``(default)``
    suffixes are stripped from the label — context markers and prose like
    opusplan's description survive, because the parser knows no model names.
    """
    assert claude_native._parse_claude_current_model(stdout) == expected


@pytest.mark.parametrize(
    ("alias", "label", "model", "expected"),
    [
        pytest.param(
            "sonnet[1m]",
            "`Sonnet 5`",
            "claude-sonnet-5[1m]",
            "Sonnet 5 (1M context)",
            id="marker-appended-outside-stripped-backticks",
        ),
        pytest.param(
            "opus[1m]",
            "`Opus 5 (1M context)`",
            "claude-opus-5[1m]",
            "Opus 5 (1M context)",
            id="marker-already-present-inside-backticks",
        ),
    ],
)
def test_claude_alias_row_marks_1m_context_consistently(
    alias: str, label: str, model: str, expected: str
) -> None:
    """A markdown-quoted harness label cannot split the 1M-context marker.

    Backticks leave at parse time, so the marker lands on plain text and
    the guard against a duplicate marker sees the name it is guarding.
    """
    resolution = claude_native._parse_claude_current_model(
        json.dumps({"type": "system", "subtype": "init", "model": model})
        + "\n"
        + json.dumps({"type": "result", "result": f"Current model: {label} (effort: high)"})
    )

    row = claude_native._claude_alias_row(alias, resolution)

    assert row == {"id": alias, "model": model, "displayName": expected}


def _picker_response(*aliases: str) -> bytes:
    return json.dumps(
        {
            "type": "control_response",
            "response": {
                "subtype": "success",
                "request_id": "model-catalog",
                "response": {"models": [{"value": alias} for alias in aliases]},
            },
        }
    ).encode()


@pytest.mark.parametrize(
    ("harness_config", "path_override", "expected_command", "expected_prefix", "with_launcher"),
    [
        ({}, None, "claude", [], False),
        ({"command": "claude-wrapper", "args": ["--"]}, None, "claude-wrapper", ["--"], False),
        (
            {"command": "env", "args": ["CLAUDE_MODE=gateway", "claude-wrapper", "--"]},
            None,
            "env",
            ["CLAUDE_MODE=gateway", "claude-wrapper", "--"],
            False,
        ),
        (
            {"command": "claude-wrapper", "args": ["--"]},
            "claude-override",
            "claude-override",
            ["--"],
            False,
        ),
        ({"command": "claude-wrapper", "args": ["--"]}, None, "claude-wrapper", ["--"], True),
    ],
    ids=["bare", "configured-wrapper", "env-wrapper", "path-override", "launcher-composition"],
)
async def test_probe_claude_model_options_uses_harness_startup_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    harness_config: dict[str, object],
    path_override: str | None,
    expected_command: str,
    expected_prefix: list[str],
    with_launcher: bool,
) -> None:
    """Enumeration and alias resolution use the terminal's command and base args."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("OMNIGENT_CLAUDE_LAUNCHER", raising=False)
    monkeypatch.delenv("OMNIGENT_CLAUDE_PATH", raising=False)
    if path_override is not None:
        monkeypatch.setenv("OMNIGENT_CLAUDE_PATH", path_override)
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({"harness": {"claude-native": harness_config}})
    )
    if with_launcher:
        from omnigent.claude_launcher import ClaudeLauncher

        class Launcher(ClaudeLauncher):
            def launch(self, command: str, args: list[str]) -> tuple[str, list[str]]:
                assert command == expected_command
                assert args[: len(expected_prefix) + 1] == [*expected_prefix, "-p"]
                return "plugin-wrapper", [command, *args]

        monkeypatch.setenv("OMNIGENT_CLAUDE_LAUNCHER", "test-launcher")
        monkeypatch.setattr("omnigent.claude_launcher._load_launcher", lambda _name: Launcher())

    class _FakeProcess:
        pid = None
        returncode = 0

        async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
            return (
                _picker_response("sonnet", "opus"),
                b"",
            )

    async def _fake_exec(command: str, *args: str, **kwargs: Any) -> _FakeProcess:
        prefix = [expected_command, *expected_prefix] if with_launcher else expected_prefix
        expected_argv = claude_native._proc.pipe_supervised_command(
            "plugin-wrapper" if with_launcher else expected_command, *prefix, "-p"
        )
        assert (command, *args)[: len(expected_argv)] == expected_argv
        # Without an apiKeyHelper to deliver, the settings only disable hooks.
        assert json.loads(args[args.index("--settings") + 1]) == {"disableAllHooks": True}
        return _FakeProcess()

    monkeypatch.setattr("asyncio.create_subprocess_exec", _fake_exec)

    probe = await claude_native.probe_claude_model_options(None)

    assert probe is not None
    assert probe.alias_rows == [
        {"id": "sonnet", "model": "sonnet", "displayName": "sonnet"},
        {"id": "opus", "model": "opus", "displayName": "opus"},
    ]
    assert probe.default_model is None


async def test_probe_claude_model_options_resolves_each_alias_via_the_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every kept alias gets its own ``--model`` resolution run.

    The harness resolves each alias itself (exact id from the init event,
    label from the printed line); rows show only the resolved label with
    1M-context resolutions marked, aliases resolving to a model an
    earlier row already covers are dropped (``best``, ``fable[1m]``, and
    ``opusplan`` here), ``default`` never becomes a row (the picker has
    its own Default choice), and a failing resolution leaves that alias's
    bare row, never the whole probe.
    """
    resolutions = {
        "sonnet": ("claude-sonnet-5", "Sonnet 5"),
        "opus": ("claude-opus-5", "Opus 5"),
        "fable": ("claude-fable-5", "Fable 5"),
        "best": ("claude-fable-5", "Fable 5"),
        "sonnet[1m]": ("claude-sonnet-5[1m]", "Sonnet 5"),
        "opus[1m]": ("claude-opus-5[1m]", "Opus 5 (1M context)"),
        "fable[1m]": ("claude-fable-5", "Fable 5"),
        "opusplan": ("claude-sonnet-5", "Opus in plan mode, else Sonnet"),
    }

    class _Run:
        pid = None

        def __init__(self, stdout: bytes, returncode: int = 0) -> None:
            self.returncode = returncode
            self._stdout = stdout

        async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
            return self._stdout, b""

    async def _fake_exec(command: str, *args: str, **kwargs: Any) -> _Run:
        if "--model" not in args:
            return _Run(
                _picker_response(
                    "sonnet",
                    "opus",
                    "haiku",
                    "fable",
                    "best",
                    "sonnet[1m]",
                    "opus[1m]",
                    "fable[1m]",
                    "opusplan",
                    "default",
                )
            )
        assert "--output-format" in args and "stream-json" in args and "--verbose" in args
        alias = args[args.index("--model") + 1]
        assert alias != "default", "the skipped alias must not spawn a resolution run"
        if alias == "haiku":
            return _Run(b"", returncode=1)
        model, label = resolutions[alias]
        events = [
            {"type": "system", "subtype": "init", "model": model},
            {"type": "result", "result": f"Current model: {label} (effort: high)"},
        ]
        return _Run("\n".join(json.dumps(event) for event in events).encode())

    monkeypatch.setattr("asyncio.create_subprocess_exec", _fake_exec)

    probe = await claude_native.probe_claude_model_options(None)

    assert probe is not None
    alias_rows = probe.alias_rows
    assert alias_rows == [
        {"id": "sonnet", "model": "claude-sonnet-5", "displayName": "Sonnet 5"},
        {"id": "opus", "model": "claude-opus-5", "displayName": "Opus 5"},
        {"id": "haiku", "model": "haiku", "displayName": "haiku"},
        {"id": "fable", "model": "claude-fable-5", "displayName": "Fable 5"},
        {
            "id": "sonnet[1m]",
            "model": "claude-sonnet-5[1m]",
            "displayName": "Sonnet 5 (1M context)",
        },
        {"id": "opus[1m]", "model": "claude-opus-5[1m]", "displayName": "Opus 5 (1M context)"},
    ]


async def test_probe_claude_model_options_runs_the_harness_under_the_launch_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The probe launches Claude Code with the exact launch env.

    Speed env vars ride along, the nonessential-traffic kill-switch is
    stripped (Claude treats it as covering the probe's own runs), and the
    apiKeyHelper is delivered via ``--settings`` — so the enumeration
    answers for the session the user would actually get.
    """
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    monkeypatch.setenv("CLAUDECODE", "1")
    captured: dict[str, Any] = {}

    class _FakeProcess:
        pid = None
        returncode = 0

        async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
            return (
                _picker_response("opus"),
                b"",
            )

    async def _fake_exec(command: str, *args: str, **kwargs: Any) -> _FakeProcess:
        if "command" not in captured:
            # The first spawn is the enumeration run; per-alias resolution
            # runs reuse the same launch env.
            captured["command"] = command
            captured["args"] = list(args)
            captured["env"] = dict(kwargs["env"])
        return _FakeProcess()

    monkeypatch.setattr("asyncio.create_subprocess_exec", _fake_exec)

    probe = await claude_native.probe_claude_model_options(_gateway_probe_config())

    assert probe is not None
    assert probe.alias_rows == [{"id": "opus", "model": "opus", "displayName": "opus"}]
    args = captured["args"]
    probe_start = args.index("-p")
    assert args[probe_start : probe_start + 3] == ["-p", "--input-format", "stream-json"]
    assert "--strict-mcp-config" in args and "--no-session-persistence" in args
    settings_payload = json.loads(args[args.index("--settings") + 1])
    assert settings_payload == {"disableAllHooks": True, "apiKeyHelper": "printf token"}
    env = captured["env"]
    assert env["ANTHROPIC_BASE_URL"] == "https://gw.example/anthropic"
    assert env["DISABLE_TELEMETRY"] == "1"
    assert env["DISABLE_AUTOUPDATER"] == "1"
    assert "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC" not in env
    assert "CLAUDECODE" not in env


async def test_probe_claude_model_options_omits_mcp_flags_under_managed_mcp_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Claude Code rejects ``--strict-mcp-config`` when ``managed-mcp.json`` exists."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    _install_managed_mcp_config(tmp_path, monkeypatch)
    spawned_args: list[list[str]] = []

    class _FakeProcess:
        pid = None
        returncode = 0

        async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
            return _picker_response("opus"), b""

    async def _fake_exec(command: str, *args: str, **kwargs: Any) -> _FakeProcess:
        spawned_args.append(list(args))
        return _FakeProcess()

    monkeypatch.setattr("asyncio.create_subprocess_exec", _fake_exec)

    probe = await claude_native.probe_claude_model_options(_gateway_probe_config())

    assert probe is not None
    assert probe.alias_rows == [{"id": "opus", "model": "opus", "displayName": "opus"}]
    assert spawned_args
    for args in spawned_args:
        assert "--strict-mcp-config" not in args
        assert "--mcp-config" not in args
        assert "--no-session-persistence" in args


async def test_claude_model_catalog_marks_the_enumerated_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The enumeration run's own model marks its row as the default."""

    async def _fake_probe(config: object) -> claude_native.ClaudeModelProbe:
        del config
        return claude_native.ClaudeModelProbe(
            alias_rows=[
                {"id": "sonnet", "model": "claude-sonnet-5", "displayName": "Sonnet 5"},
                {"id": "opus", "model": "claude-opus-5", "displayName": "Opus 5"},
            ],
            default_model="claude-opus-5",
            default_label="Opus 5",
        )

    monkeypatch.setattr(claude_native, "probe_claude_model_options", _fake_probe)
    rows = await claude_native.claude_model_catalog(None)
    assert rows is not None
    assert [row["id"] for row in rows] == ["sonnet", "opus"]
    assert "isDefault" not in rows[0]
    assert rows[1]["isDefault"] is True


# ── live gateway model listing (mirrors pi #7007) ─────────────────────────


def _models_transport(ids: list[str]) -> httpx.MockTransport:
    """A transport whose /v1/models returns *ids* in OpenAI listing shape."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": i} for i in ids]})

    return httpx.MockTransport(handler)


def _anthropic_gateway_listing_provider(base_url: str = "https://litellm.example") -> Any:
    from omnigent.models.model_catalog import ResolvedModelProvider

    return ResolvedModelProvider(
        kind="gateway", family="anthropic", base_url=base_url, api_key="sk-test"
    )


def _listing_gateway_config(base_url: str = "https://litellm.example") -> Any:
    # Mirror _provider_config_for_native_claude: the listing provider's base_url
    # is the same value written to ANTHROPIC_BASE_URL.
    return replace(
        _gateway_probe_config(ANTHROPIC_BASE_URL=base_url),
        listing_provider=_anthropic_gateway_listing_provider(base_url),
    )


def test_gateway_claude_listing_wildcard_serves_canonical() -> None:
    """A LiteLLM-style ``claude-*`` wildcard marks the gateway canonical."""
    transport = _models_transport(["claude-*", "gpt-5.6-sol", "ds4"])
    serves, concrete = claude_native._gateway_claude_listing(
        _anthropic_gateway_listing_provider(), transport=transport
    )
    assert serves is True
    assert concrete == ()


def test_gateway_claude_listing_concrete_ids() -> None:
    """Concrete bare claude ids are canonical and returned verbatim."""
    transport = _models_transport(["claude-sonnet-4-5", "claude-opus-4-1", "gpt-5.6"])
    serves, concrete = claude_native._gateway_claude_listing(
        _anthropic_gateway_listing_provider(), transport=transport
    )
    assert serves is True
    assert concrete == ("claude-sonnet-4-5", "claude-opus-4-1")


def test_gateway_claude_listing_namespaced_is_not_canonical() -> None:
    """OpenRouter's ``anthropic/claude-*`` ids are NOT bare canonical."""
    transport = _models_transport(
        ["anthropic/claude-opus-5", "anthropic/claude-sonnet-5", "openai/gpt-5"]
    )
    serves, concrete = claude_native._gateway_claude_listing(
        _anthropic_gateway_listing_provider(), transport=transport
    )
    assert serves is False
    assert concrete == ()


def test_gateway_claude_listing_unreachable_is_undetermined() -> None:
    """An unreachable endpoint is undetermined (None) so the caller fails open."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    serves, concrete = claude_native._gateway_claude_listing(
        _anthropic_gateway_listing_provider(), transport=httpx.MockTransport(handler)
    )
    assert (serves, concrete) == (None, ())


def test_gateway_claude_listing_empty_is_undetermined() -> None:
    """A 200 with no models proves nothing about namespacing → undetermined."""
    transport = _models_transport([])
    serves, concrete = claude_native._gateway_claude_listing(
        _anthropic_gateway_listing_provider(), transport=transport
    )
    assert (serves, concrete) == (None, ())


def test_gateway_claude_listing_is_case_sensitive() -> None:
    """A differently-cased id doesn't prove the lowercase claude-* rows work."""
    transport = _models_transport(["CLAUDE-SONNET-5", "openai/gpt-5"])
    serves, concrete = claude_native._gateway_claude_listing(
        _anthropic_gateway_listing_provider(), transport=transport
    )
    assert serves is False
    assert concrete == ()


def test_provider_config_for_native_claude_records_listing_provider() -> None:
    """The gateway provider config carries an enumeration descriptor (no I/O)."""
    from omnigent.onboarding.provider_config import load_providers

    entry = load_providers(
        {
            "providers": {
                "gw": {
                    "kind": "gateway",
                    "anthropic": {
                        "base_url": "https://litellm.example",
                        "auth_command": "my-cli print-token",
                    },
                }
            }
        }
    )["gw"]

    cfg = claude_native._provider_config_for_native_claude(entry)
    assert cfg is not None
    lp = cfg.listing_provider
    assert lp is not None
    assert (lp.kind, lp.family, lp.base_url) == ("gateway", "anthropic", "https://litellm.example")
    assert lp.auth_command == "my-cli print-token"
    # The listing endpoint is exactly the launch endpoint (what production hits).
    assert lp.base_url == cfg.env["ANTHROPIC_BASE_URL"]


async def test_claude_model_catalog_keeps_rows_when_gateway_lists_canonical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gateway whose live listing serves canonical ids keeps its claude-* rows.

    The "Models unavailable" regression: without the live listing the hostname
    heuristic would drop every claude-* row on a non-anthropic.com gateway.
    """

    async def _fake_probe(config: object) -> claude_native.ClaudeModelProbe:
        del config
        return claude_native.ClaudeModelProbe(
            alias_rows=[
                {"id": "sonnet", "model": "claude-sonnet-4-5", "displayName": "Sonnet 4.5"},
                {"id": "opus", "model": "claude-opus-4-8", "displayName": "Opus 4.8"},
            ],
            default_model="claude-opus-4-8",
            default_label="Opus 4.8",
        )

    monkeypatch.setattr(claude_native, "probe_claude_model_options", _fake_probe)
    monkeypatch.setattr(
        claude_native, "_gateway_claude_listing", lambda lp, *, transport=None: (True, ())
    )
    rows = await claude_native.claude_model_catalog(_listing_gateway_config())
    assert rows is not None
    assert [row["id"] for row in rows] == ["sonnet", "opus"]
    assert rows[1]["isDefault"] is True


async def test_claude_model_catalog_keeps_rows_when_listing_undetermined(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient listing failure (None) fails OPEN — the probe rows survive.

    Regression for the fail-open contract: a configured gateway provider must
    not blank the picker (and cache it empty) on a momentary /v1/models blip.
    """

    async def _fake_probe(config: object) -> claude_native.ClaudeModelProbe:
        del config
        return claude_native.ClaudeModelProbe(
            alias_rows=[
                {"id": "sonnet", "model": "claude-sonnet-4-5", "displayName": "Sonnet 4.5"},
                {"id": "opus", "model": "claude-opus-4-8", "displayName": "Opus 4.8"},
            ],
            default_model="claude-opus-4-8",
            default_label="Opus 4.8",
        )

    monkeypatch.setattr(claude_native, "probe_claude_model_options", _fake_probe)
    monkeypatch.setattr(
        claude_native, "_gateway_claude_listing", lambda lp, *, transport=None: (None, ())
    )
    rows = await claude_native.claude_model_catalog(_listing_gateway_config())
    assert [row["id"] for row in rows] == ["sonnet", "opus"]
    assert rows[1]["isDefault"] is True


async def test_claude_model_catalog_drops_rows_when_gateway_is_namespaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gateway whose listing has no bare claude-* (OpenRouter) drops the rows."""

    async def _fake_probe(config: object) -> claude_native.ClaudeModelProbe:
        del config
        return claude_native.ClaudeModelProbe(
            alias_rows=[
                {"id": "sonnet", "model": "claude-sonnet-4-5", "displayName": "Sonnet 4.5"},
            ],
            default_model="claude-sonnet-4-5",
            default_label="Sonnet 4.5",
        )

    monkeypatch.setattr(claude_native, "probe_claude_model_options", _fake_probe)
    monkeypatch.setattr(
        claude_native, "_gateway_claude_listing", lambda lp, *, transport=None: (False, ())
    )
    rows = await claude_native.claude_model_catalog(
        _listing_gateway_config("https://openrouter.example")
    )
    assert rows == []


async def test_claude_model_catalog_surfaces_concrete_gateway_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concrete claude ids the gateway lists are added, deduped against the probe."""

    async def _fake_probe(config: object) -> claude_native.ClaudeModelProbe:
        del config
        return claude_native.ClaudeModelProbe(
            alias_rows=[
                {"id": "sonnet", "model": "claude-sonnet-4-5", "displayName": "Sonnet 4.5"},
            ],
            default_model="claude-sonnet-4-5",
            default_label="Sonnet 4.5",
        )

    monkeypatch.setattr(claude_native, "probe_claude_model_options", _fake_probe)
    monkeypatch.setattr(
        claude_native,
        "_gateway_claude_listing",
        lambda lp, *, transport=None: (True, ("claude-sonnet-4-5", "claude-haiku-4-5")),
    )
    rows = await claude_native.claude_model_catalog(_listing_gateway_config())
    ids = [row["model"] for row in rows]
    assert "claude-haiku-4-5" in ids
    assert ids.count("claude-sonnet-4-5") == 1


def test_catalog_fingerprint_includes_listing_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A config carrying a listing endpoint fingerprints distinctly from one without."""
    _point_claude_at(monkeypatch, tmp_path / "claude")
    (tmp_path / "claude").write_text("binary")
    cfg_plain = _gateway_probe_config()
    cfg_listing = replace(
        cfg_plain,
        listing_provider=_anthropic_gateway_listing_provider("https://gw.example"),
    )
    assert claude_native.claude_catalog_fingerprint(
        cfg_plain
    ) != claude_native.claude_catalog_fingerprint(cfg_listing)


async def test_claude_model_catalog_appends_an_off_list_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A settings-pinned default absent from the aliases becomes its own row.

    On this shape a bare launch runs a model no alias resolves to (e.g. a
    ``settings.json`` ``ANTHROPIC_MODEL`` pin); the catalog appends it as a
    row so every visible row is launchable and the Default label is honest.
    """

    async def _fake_probe(config: object) -> claude_native.ClaudeModelProbe:
        del config
        return claude_native.ClaudeModelProbe(
            alias_rows=[
                {"id": "sonnet", "model": "claude-sonnet-5", "displayName": "Sonnet 5"},
            ],
            default_model="claude-opus-4-8[1m]",
            default_label="Opus 4.8 (1M context)",
        )

    monkeypatch.setattr(claude_native, "probe_claude_model_options", _fake_probe)
    rows = await claude_native.claude_model_catalog(None)
    assert rows is not None
    assert rows[-1] == {
        "id": "claude-opus-4-8[1m]",
        "model": "claude-opus-4-8[1m]",
        "displayName": "Opus 4.8 (1M context)",
        "isDefault": True,
    }


async def test_claude_model_catalog_never_appends_an_unservable_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bare-Anthropic default is not appended on a gateway endpoint.

    The gateway rejects canonical Anthropic spellings, so claiming claude's
    own default is launchable there would offer a row that cannot work.
    """

    async def _fake_probe(config: object) -> claude_native.ClaudeModelProbe:
        del config
        return claude_native.ClaudeModelProbe(
            alias_rows=[
                {
                    "id": "sonnet",
                    "model": "databricks-claude-sonnet-5",
                    "displayName": "Sonnet 5",
                },
                {"id": "fable", "model": "claude-fable-5", "displayName": "Fable 5"},
            ],
            default_model="claude-opus-5[1m]",
            default_label="Opus 5 (1M context)",
        )

    monkeypatch.setattr(claude_native, "probe_claude_model_options", _fake_probe)
    rows = await claude_native.claude_model_catalog(_gateway_probe_config())
    assert rows is not None
    # The unservable alias row is filtered AND the unservable default is not
    # appended; no row claims the default.
    assert [row["id"] for row in rows] == ["sonnet"]
    assert all(row.get("isDefault") is not True for row in rows)


async def test_claude_model_catalog_marks_the_launch_pin_as_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider-configured shape's default is its LAUNCH PIN, not claude's.

    Default launches on these shapes pass ``--model <config.model>``
    explicitly, so that pin — not the enumeration run's own model — is what
    a Default launch actually runs. The gateway-entry shape (one pinned
    alias) must mark its row, or the picker reads a bare "Default".
    """

    async def _fake_probe(config: object) -> claude_native.ClaudeModelProbe:
        del config
        return claude_native.ClaudeModelProbe(
            alias_rows=[
                {
                    "id": "opus",
                    "model": "system.ai.claude-opus-4-8[1m]",
                    "displayName": "Opus 4.8 (1M context)",
                }
            ],
            default_model=None,
            default_label=None,
        )

    monkeypatch.setattr(claude_native, "probe_claude_model_options", _fake_probe)
    config = claude_native.ClaudeNativeUcodeConfig(
        env={
            "ANTHROPIC_BASE_URL": "https://gw.example/anthropic",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-4-8[1m]",
        },
        api_key_helper="printf token",
        model="system.ai.claude-opus-4-8[1m]",
    )
    rows = await claude_native.claude_model_catalog(config)
    assert rows == [
        {
            "id": "opus",
            "model": "system.ai.claude-opus-4-8[1m]",
            "displayName": "Opus 4.8 (1M context)",
            "isDefault": True,
        }
    ]


@pytest.mark.parametrize("picker_state", ["listed", "off-list", "disabled", "empty"])
async def test_custom_provider_catalog_preserves_declared_anthropic_model(
    monkeypatch: pytest.MonkeyPatch, picker_state: str
) -> None:
    """A custom endpoint may explicitly serve canonical Anthropic model IDs."""
    model = "claude-sonnet-4-20250514"

    async def probe(config: object) -> claude_native.ClaudeModelProbe:
        return claude_native.ClaudeModelProbe(
            alias_rows=[
                {"id": "opus", "model": "claude-opus-5", "displayName": "Opus"},
                *(
                    [{"id": "sonnet", "model": model, "displayName": "Sonnet"}]
                    if picker_state == "listed"
                    else []
                ),
            ],
            default_model="claude-opus-5",
            disabled_models=frozenset({model}) if picker_state == "disabled" else frozenset(),
            empty_picker=picker_state == "empty",
        )

    monkeypatch.setattr(claude_native, "probe_claude_model_options", probe)
    config = claude_native.ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BASE_URL": "https://proxy.example/anthropic"},
        model=model,
        routable_models=(model,),
    )
    rows = await claude_native.claude_model_catalog(config)
    if picker_state in {"disabled", "empty"}:
        assert rows == []
    else:
        assert rows == [
            {
                "id": "sonnet" if picker_state == "listed" else model,
                "model": model,
                "displayName": "Sonnet" if picker_state == "listed" else model,
                "isDefault": True,
            }
        ]


def test_catalog_fingerprint_changes_with_declared_routable_models(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A new provider declaration must not reuse an empty filtered catalog."""
    _point_claude_at(monkeypatch, tmp_path / "claude")
    (tmp_path / "claude").write_text("binary")
    kwargs = {"env": {"ANTHROPIC_BASE_URL": "https://proxy.example/anthropic"}}
    unknown = claude_native.ClaudeNativeUcodeConfig(**kwargs)
    declared = claude_native.ClaudeNativeUcodeConfig(
        **kwargs, routable_models=("claude-sonnet-4-20250514",)
    )
    assert claude_native.claude_catalog_fingerprint(unknown) != (
        claude_native.claude_catalog_fingerprint(declared)
    )


async def test_claude_launch_catalog_reads_the_store_then_probes_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The launch catalog is store-first; a miss probes once and persists."""
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    calls: list[int] = []

    async def _fake_catalog(config: object) -> list[dict[str, object]]:
        del config
        calls.append(1)
        return [{"id": "sonnet", "model": "claude-sonnet-5", "isDefault": True}]

    monkeypatch.setattr(claude_native, "claude_model_catalog", _fake_catalog)
    first = await claude_native.claude_launch_catalog(None)
    second = await claude_native.claude_launch_catalog(None)
    assert first == second == [{"id": "sonnet", "model": "claude-sonnet-5", "isDefault": True}]
    assert len(calls) == 1, "the second read must come from the store, not a re-probe"


async def test_probe_claude_model_options_returns_none_on_probe_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failing harness run yields None so callers keep configured rows."""
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

    class _FailedProcess:
        pid = None
        returncode = 1

        async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
            return b"", b"boom"

    async def _fake_exec(command: str, *args: str, **kwargs: Any) -> _FailedProcess:
        return _FailedProcess()

    monkeypatch.setattr("asyncio.create_subprocess_exec", _fake_exec)

    assert await claude_native.probe_claude_model_options(_gateway_probe_config()) is None


def _subscription_catalog() -> list[dict[str, object]]:
    """
    A direct-login catalog: alias rows plus the appended settings default."""
    return [
        {"id": "sonnet", "model": "claude-sonnet-5", "displayName": "Sonnet 5"},
        {"id": "opus", "model": "claude-opus-5", "displayName": "Opus 5"},
        {"id": "fable", "model": "fable", "displayName": "fable"},
        {"id": "opus[1m]", "model": "claude-opus-5[1m]", "displayName": "Opus 5 (1M context)"},
        {
            "id": "claude-opus-4-8[1m]",
            "model": "claude-opus-4-8[1m]",
            "displayName": "Opus 4.8 (1M context)",
            "isDefault": True,
        },
    ]


@pytest.mark.parametrize(
    ("model", "config", "served"),
    [
        # Exact rows always serve: a picker id, a wire model, the appended default.
        ("opus", None, True),
        ("claude-sonnet-5", None, True),
        ("claude-opus-4-8[1m]", None, True),
        # A canonical id the endpoint serves but no row spells: the default's
        # plain twin, an older generation, the bare id behind a bare alias row,
        # a 1M request on a listed family.
        ("claude-opus-4-8", None, True),
        ("claude-sonnet-4-5-20250929", None, True),
        ("claude-fable-5", None, True),
        ("claude-sonnet-5[1m]", None, True),
        # Anthropic's own endpoint behind a key serves canonical ids too.
        (
            "claude-opus-4-8",
            claude_native.ClaudeNativeUcodeConfig(
                env={"ANTHROPIC_BASE_URL": "https://api.anthropic.com"},
                api_key_helper="printf sk-key",
            ),
            True,
        ),
        # A family the catalog does not list is a genuinely stale pick.
        ("claude-haiku-4-5", None, False),
        ("claude-mythos-5", None, False),
        # Not a canonical Anthropic id: only an exact row could serve it.
        ("gpt-5.4", None, False),
        ("", None, False),
        # Gateways and Bedrock route their own spellings only.
        (
            "claude-opus-4-8",
            claude_native.ClaudeNativeUcodeConfig(
                env={"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"},
                api_key_helper="printf sk-key",
            ),
            False,
        ),
        (
            "claude-opus-4-8",
            claude_native.ClaudeNativeUcodeConfig(
                env={"ANTHROPIC_BEDROCK_BASE_URL": "https://bedrock.example"},
                api_key_helper=None,
            ),
            False,
        ),
    ],
)
def test_claude_catalog_serves_model(
    model: str, config: claude_native.ClaudeNativeUcodeConfig | None, served: bool
) -> None:
    """
    Exact rows serve; a canonical id serves on a canonical endpoint when its family is listed."""
    assert (
        claude_native.claude_catalog_serves_model(_subscription_catalog(), model, config) is served
    )


def _gateway_catalog() -> list[dict[str, object]]:
    """A gateway-probed catalog: alias rows onto bare wire models."""
    return [
        {"id": "sonnet", "model": "claude-sonnet-5", "displayName": "Sonnet 5"},
        {"id": "opus[1m]", "model": "claude-opus-4-8[1m]", "displayName": "Opus 4.8 (1M)"},
        {"id": "haiku", "model": "claude-haiku-4-5", "displayName": "Haiku 4.5"},
    ]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        # A gateway/catalog-namespace pin folds onto the row's wire model.
        ("system.ai.claude-sonnet-5", "claude-sonnet-5"),
        ("databricks-claude-sonnet-5", "claude-sonnet-5"),
        ("system.ai.claude-opus-4-8[1m]", "claude-opus-4-8[1m]"),
        # Case is mechanical too.
        ("SYSTEM.AI.Claude-Sonnet-5", "claude-sonnet-5"),
        # An exact row keeps the caller's spelling untouched.
        ("claude-sonnet-5", "claude-sonnet-5"),
        ("opus[1m]", "opus[1m]"),
        # The 1M marker distinguishes requests: a bare pin never folds onto a
        # [1m]-only row, and vice versa.
        ("system.ai.claude-opus-4-8", None),
        ("system.ai.claude-haiku-4-5[1m]", None),
        # A model no row denotes stays refused.
        ("system.ai.claude-mythos-9", None),
        ("databricks-gpt-5-5", None),
        ("", None),
    ],
)
def test_claude_catalog_launch_spelling_folds_gateway_namespaces(
    model: str, expected: str | None
) -> None:
    """A served model pinned in the gateway spelling folds onto the catalog's."""
    assert claude_native.claude_catalog_launch_spelling(_gateway_catalog(), model) == expected


def test_claude_catalog_launch_spelling_refuses_an_ambiguous_fold() -> None:
    """Two rows spelling different launch ids for one fold cannot pick either."""
    rows = [
        {"id": "sonnet", "model": "claude-sonnet-5"},
        {"id": "sonnet-gw", "model": "system.ai.claude-sonnet-5"},
    ]
    assert claude_native.claude_catalog_launch_spelling(rows, "databricks-claude-sonnet-5") is None


@pytest.mark.parametrize(
    ("config", "label"),
    [
        (None, "Claude Code's own login"),
        (
            claude_native.ClaudeNativeUcodeConfig(
                env={
                    "ANTHROPIC_BASE_URL": "https://user:secret@gateway.example:8443/anthropic?sig=1"
                },
                api_key_helper="printf sk-key",
            ),
            "the gateway at https://gateway.example:8443",
        ),
        (
            claude_native.ClaudeNativeUcodeConfig(
                env={"ANTHROPIC_BEDROCK_BASE_URL": "https://bedrock.example/v1"},
                api_key_helper=None,
            ),
            "the Bedrock endpoint at https://bedrock.example",
        ),
    ],
)
def test_claude_launch_endpoint_label_names_where_inference_goes(
    config: claude_native.ClaudeNativeUcodeConfig | None, label: str
) -> None:
    """
    The label names only the endpoint's origin: no path, userinfo, or query.
    """
    assert claude_native.claude_launch_endpoint_label(config) == label


# ── Bare --resume picker: host scoping and concise errors ────────────


def test_resolve_session_id_for_resume_threads_local_host_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bare ``--resume`` scopes the picker to this machine's host id.

    Native transcript/workspace state is host-local; without the
    invoking host id the picker offers dead-end rows from other hosts.
    """
    from omnigent.host import identity as host_identity

    captured: dict[str, Any] = {}

    async def fake_picker(client: Any, **kwargs: Any) -> str | None:
        """Capture the picker kwargs; skip any real listing."""
        del client
        captured.update(kwargs)
        return "conv_picked"

    monkeypatch.setattr(
        "omnigent.repl._resume_picker.pick_conversation_by_wrapper_label_from_sdk",
        fake_picker,
    )
    monkeypatch.setattr(
        host_identity,
        "load_host_identity_if_present",
        lambda *a, **k: host_identity.HostIdentity(
            host_id="aaaa1111aaaa1111aaaa1111aaaa1111", name="test-host"
        ),
    )

    resolved = claude_native._resolve_session_id_for_resume(
        base_url="http://127.0.0.1:1",
        headers={},
        session_id=None,
        resume_picker=True,
    )
    assert resolved == "conv_picked"
    assert captured["host_id"] == "aaaa1111aaaa1111aaaa1111aaaa1111"


def test_resolve_session_id_for_resume_unregistered_machine_lists_unfiltered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No persisted host identity → the picker lists without a host filter.

    The lookup must be read-only: resolving a resume must never mint a
    host identity on a machine that is not a host.
    """
    from omnigent.host import identity as host_identity

    captured: dict[str, Any] = {}

    async def fake_picker(client: Any, **kwargs: Any) -> str | None:
        """Capture the picker kwargs; skip any real listing."""
        del client
        captured.update(kwargs)
        return None

    monkeypatch.setattr(
        "omnigent.repl._resume_picker.pick_conversation_by_wrapper_label_from_sdk",
        fake_picker,
    )
    monkeypatch.setattr(host_identity, "load_host_identity_if_present", lambda *a, **k: None)

    resolved = claude_native._resolve_session_id_for_resume(
        base_url="http://127.0.0.1:1",
        headers={},
        session_id=None,
        resume_picker=True,
    )
    assert resolved is None
    assert captured["host_id"] is None


def test_resolve_session_id_for_resume_wraps_sdk_error_as_click_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A persistent SDK failure surfaces as a concise ``ClickException``.

    The bare-``--resume`` journey must never end in a raw SDK
    traceback: a list failure that outlives the picker's bounded
    retries (e.g. a persistent 429) becomes a one-line CLI error.
    """
    from omnigent_client import RateLimitedError

    from omnigent.host import identity as host_identity

    async def fake_picker(client: Any, **kwargs: Any) -> str | None:
        """Simulate the list call failing past the retry budget."""
        del client, kwargs
        raise RateLimitedError("rate limited", 429, "rate_limited")

    monkeypatch.setattr(
        "omnigent.repl._resume_picker.pick_conversation_by_wrapper_label_from_sdk",
        fake_picker,
    )
    monkeypatch.setattr(host_identity, "load_host_identity_if_present", lambda *a, **k: None)

    with pytest.raises(click.ClickException) as exc_info:
        claude_native._resolve_session_id_for_resume(
            base_url="http://127.0.0.1:1",
            headers={},
            session_id=None,
            resume_picker=True,
        )
    assert "Could not list sessions to resume" in exc_info.value.message


def test_resolve_session_id_for_resume_explicit_id_bypasses_host_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit ``--resume <id>`` returns as-is — no picker, no filtering."""

    def boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("picker must not run for explicit --resume <id>")

    monkeypatch.setattr(
        "omnigent.repl._resume_picker.pick_conversation_by_wrapper_label_from_sdk",
        boom,
    )
    resolved = claude_native._resolve_session_id_for_resume(
        base_url="http://127.0.0.1:1",
        headers={},
        session_id="conv_explicit",
        resume_picker=False,
    )
    assert resolved == "conv_explicit"


def test_resolve_session_id_for_resume_partial_env_identity_is_concise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A half-set host-identity env pair fails as a concise CLI error.

    ``load_host_identity_if_present`` raises ``ValueError`` when only
    one of the managed-host launch env vars is set; bare ``--resume``
    must surface that as a ``ClickException``, not a raw traceback.
    """
    from omnigent.host import identity as host_identity

    def boom(*args: Any, **kwargs: Any) -> None:
        raise ValueError("OMNIGENT_HOST_ID and OMNIGENT_HOST_NAME must be set together")

    monkeypatch.setattr(host_identity, "load_host_identity_if_present", boom)

    with pytest.raises(click.ClickException) as exc_info:
        claude_native._resolve_session_id_for_resume(
            base_url="http://127.0.0.1:1",
            headers={},
            session_id=None,
            resume_picker=True,
        )
    assert "host identity" in exc_info.value.message


# ── catalog fingerprint keys on the CLI binary ───────────


def _point_claude_at(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Make the fingerprint resolve the Claude binary to *path*."""
    monkeypatch.setattr(
        "omnigent.claude_launcher.resolve_claude_launch",
        lambda command, args: (str(path), list(args)),
    )


@pytest.mark.parametrize("wrapped", [False, True])
def test_catalog_fingerprint_changes_when_the_cli_is_upgraded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wrapped: bool
) -> None:
    """An upgraded Claude Code misses the catalog its predecessor wrote.

    The catalog stores the model names one binary printed. Without the
    binary in the key, an upgrade keeps serving the old names until the
    entry ages out, which hides models a release adds or renames.
    """
    old_release = tmp_path / "2.1.247"
    new_release = tmp_path / "2.1.250"
    old_release.write_text("old")
    new_release.write_text("newer build")
    old_release.chmod(0o755)
    new_release.chmod(0o755)
    link = tmp_path / "claude"
    link.symlink_to(old_release)
    _point_claude_at(monkeypatch, link)
    if wrapped:
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setattr(
            "omnigent.claude_launcher.resolve_claude_launch",
            lambda command, args: ("env", [str(link), *args]),
        )

    before = claude_native.claude_catalog_fingerprint(None)

    link.unlink()
    link.symlink_to(new_release)
    after = claude_native.claude_catalog_fingerprint(None)

    assert before != after


def test_catalog_fingerprint_is_stable_for_one_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unchanged binary keeps its catalog, so no probe is repaid."""
    binary = tmp_path / "claude"
    binary.write_text("build")
    _point_claude_at(monkeypatch, binary)

    assert claude_native.claude_catalog_fingerprint(None) == (
        claude_native.claude_catalog_fingerprint(None)
    )


def test_catalog_fingerprint_survives_a_missing_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A binary the resolver cannot find still yields a usable key."""
    _point_claude_at(monkeypatch, tmp_path / "absent")

    assert isinstance(claude_native.claude_catalog_fingerprint(None), str)


def test_catalog_fingerprint_changes_with_launch_command_and_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed wrapper or its mode must not reuse the previous model catalog."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("OMNIGENT_CLAUDE_LAUNCHER", raising=False)
    monkeypatch.delenv("OMNIGENT_CLAUDE_PATH", raising=False)
    fingerprints = {claude_native.claude_catalog_fingerprint(None)}
    for command, args in [
        ("claude-wrapper-a", ["--"]),
        ("claude-wrapper-b", ["--"]),
        ("env", ["CLAUDE_MODE=direct", "claude-wrapper-a", "--"]),
        ("env", ["CLAUDE_MODE=gateway", "claude-wrapper-a", "--"]),
    ]:
        (tmp_path / "config.yaml").write_text(
            yaml.safe_dump({"harness": {"claude-native": {"command": command, "args": args}}})
        )
        fingerprint = claude_native.claude_catalog_fingerprint(None)
        assert fingerprint not in fingerprints
        assert claude_native.claude_catalog_fingerprint(None) == fingerprint
        fingerprints.add(fingerprint)

    for invocation in [
        ("plugin-wrapper-a", ["--mode=direct"]),
        ("plugin-wrapper-b", ["--mode=direct"]),
        ("plugin-wrapper-b", ["--mode=gateway"]),
    ]:
        monkeypatch.setattr(
            "omnigent.claude_launcher.resolve_claude_launch",
            lambda *_args, result=invocation: result,
        )
        fingerprint = claude_native.claude_catalog_fingerprint(None)
        assert fingerprint not in fingerprints
        assert claude_native.claude_catalog_fingerprint(None) == fingerprint
        fingerprints.add(fingerprint)


# ── ambient gateway detection ─────────────────────────────


def test_managed_gateway_rejects_uncataloged_canonical_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    managed_settings = tmp_path / "managed-settings.json"
    managed_settings.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"}})
    )
    monkeypatch.setattr(claude_native, "_CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_settings,))
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    rows = [{"id": "opus", "model": "system.ai.claude-opus-5-5[1m]"}]

    assert claude_native._ambient_env_is_non_anthropic_gateway() is True
    assert not claude_native.claude_catalog_serves_model(rows, "claude-opus-4-8", None)
    assert claude_native.claude_catalog_serves_model(rows, "opus", None)
    assert claude_native.claude_catalog_serves_model(rows, "system.ai.claude-opus-5-5[1m]", None)
    rows.append({"id": "canonical", "model": "claude-opus-4-8"})
    assert claude_native.claude_catalog_serves_model(rows, "claude-opus-4-8", None)


def test_ambient_passthrough_catalog_serves_canonical_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bare rows in the catalog mean the ambient gateway routes canonical ids.

    The catalog build keeps them only after asking the gateway, so the launch
    gate folds an uncataloged canonical id onto a listed family the same way
    it does for Claude's own login; a family the catalog lacks still refuses.
    """
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://litellm.gateway.example")
    rows = [
        {"id": "opus[1m]", "model": "claude-opus-5-5[1m]"},
        {"id": "sonnet", "model": "claude-sonnet-5"},
    ]

    assert claude_native.claude_catalog_serves_model(rows, "claude-sonnet-4-20250514", None)
    assert not claude_native.claude_catalog_serves_model(rows, "claude-haiku-4-5", None)
    assert not claude_native.claude_catalog_serves_model(
        [{"id": "opus", "model": "system.ai.claude-opus-5-5[1m]"}], "claude-opus-4-8", None
    )


@pytest.mark.parametrize(
    ("managed_url", "env_url", "is_gateway"),
    [
        ("https://gateway.example/anthropic", "https://api.anthropic.com", True),
        ("https://api.anthropic.com", "https://gateway.example/anthropic", False),
    ],
)
def test_managed_gateway_endpoint_takes_precedence(
    managed_url: str,
    env_url: str,
    is_gateway: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _point_claude_at(monkeypatch, tmp_path / "claude")
    (tmp_path / "claude").write_text("binary")
    managed_settings = tmp_path / "managed-settings.json"
    managed_settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": managed_url}}))
    monkeypatch.setattr(claude_native, "_CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_settings,))
    monkeypatch.setenv("ANTHROPIC_BASE_URL", env_url)
    fingerprint = claude_native.claude_catalog_fingerprint(None)

    assert claude_native._ambient_env_is_non_anthropic_gateway() is is_gateway
    monkeypatch.delenv("ANTHROPIC_BASE_URL")
    assert claude_native.claude_catalog_fingerprint(None) == fingerprint


@pytest.mark.parametrize(
    ("managed", "user", "process", "effective", "leaves_login"),
    [
        pytest.param(
            {"CLAUDE_CODE_USE_BEDROCK": "0"},
            {"CLAUDE_CODE_USE_BEDROCK": "1"},
            {},
            {"CLAUDE_CODE_USE_BEDROCK": "0"},
            False,
            id="managed-off-over-user-on",
        ),
        pytest.param(
            {},
            {"CLAUDE_CODE_USE_VERTEX": "1"},
            {"CLAUDE_CODE_USE_VERTEX": "0"},
            {"CLAUDE_CODE_USE_VERTEX": "1"},
            True,
            id="user-on-over-process-off",
        ),
        pytest.param(
            {},
            {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"},
            {"ANTHROPIC_BASE_URL": "https://gateway.example"},
            {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"},
            False,
            id="user-anthropic-over-process-gateway",
        ),
        pytest.param(
            {"ANTHROPIC_BASE_URL": "https://gateway.example"},
            {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"},
            {},
            {"ANTHROPIC_BASE_URL": "https://gateway.example"},
            True,
            id="managed-gateway-over-user-anthropic",
        ),
        pytest.param(
            {},
            {},
            {"CLAUDE_CODE_USE_FOUNDRY": "on"},
            {"CLAUDE_CODE_USE_FOUNDRY": "on"},
            True,
            id="process-foundry-on",
        ),
        pytest.param(
            {},
            {},
            {"CLAUDE_CODE_USE_GATEWAY": "1"},
            {"CLAUDE_CODE_USE_GATEWAY": "1"},
            True,
            id="process-gateway-on",
        ),
    ],
)
def test_ambient_transport_takes_managed_then_user_then_process_values(
    managed: dict[str, str],
    user: dict[str, str],
    process: dict[str, str],
    effective: dict[str, str],
    leaves_login: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each transport setting comes from managed settings, else user settings, else the env."""
    for name in ("ANTHROPIC_BASE_URL", *claude_native._CLAUDE_TRANSPORT_FLAGS):
        monkeypatch.delenv(name, raising=False)
    managed_settings = tmp_path / "managed-settings.json"
    managed_settings.write_text(json.dumps({"env": managed}))
    monkeypatch.setattr(claude_native, "_CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_settings,))
    (tmp_path / "claude-config").mkdir()
    (tmp_path / "claude-config" / "settings.json").write_text(json.dumps({"env": user}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    for name, value in process.items():
        monkeypatch.setenv(name, value)

    transport = claude_native.claude_ambient_transport()

    assert dict(transport.env) == effective
    assert transport.leaves_login() is leaves_login


def test_catalog_fingerprint_changes_with_managed_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _point_claude_at(monkeypatch, tmp_path / "claude")
    (tmp_path / "claude").write_text("binary")
    managed_settings = tmp_path / "managed-settings.json"
    monkeypatch.setattr(claude_native, "_CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_settings,))
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    managed_settings.write_text("{}")
    direct = claude_native.claude_catalog_fingerprint(None)
    managed_settings.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"}})
    )

    assert claude_native.claude_catalog_fingerprint(None) != direct


def test_ambient_env_is_non_anthropic_gateway_detects_databricks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambient ANTHROPIC_BASE_URL pointing to Databricks is a gateway."""
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gw.example.databricks.com/serving/v1")
    assert claude_native._ambient_env_is_non_anthropic_gateway() is True


def test_ambient_env_is_non_anthropic_gateway_allows_anthropic_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambient ANTHROPIC_BASE_URL pointing to Anthropic is NOT a gateway."""
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
    assert claude_native._ambient_env_is_non_anthropic_gateway() is False


def test_ambient_env_is_non_anthropic_gateway_allows_anthropic_subdomain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambient ANTHROPIC_BASE_URL on an Anthropic subdomain is NOT a gateway."""
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://test.anthropic.com")
    assert claude_native._ambient_env_is_non_anthropic_gateway() is False


def test_ambient_env_is_non_anthropic_gateway_returns_false_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ambient ANTHROPIC_BASE_URL means not a gateway."""
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    assert claude_native._ambient_env_is_non_anthropic_gateway() is False


def test_catalog_fingerprint_tracks_the_ambient_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed ambient credential re-probes the same gateway."""
    _point_claude_at(monkeypatch, tmp_path / "claude")
    (tmp_path / "claude").write_text("binary")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://litellm.gateway.example")
    without_credential = claude_native.claude_catalog_fingerprint(None)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "sk-ant-first")
    first = claude_native.claude_catalog_fingerprint(None)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "sk-ant-second")
    second = claude_native.claude_catalog_fingerprint(None)
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "x-litellm-api-key: sk-virtual")
    with_header = claude_native.claude_catalog_fingerprint(None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-api")
    with_api_key = claude_native.claude_catalog_fingerprint(None)
    (tmp_path / "claude-config").mkdir()
    (tmp_path / "claude-config" / "settings.json").write_text(
        json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": "sk-user"}})
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    user_credential = claude_native.claude_catalog_fingerprint(None)
    managed = tmp_path / "managed-settings.json"
    managed.write_text(json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": "sk-managed"}}))
    monkeypatch.setattr(claude_native, "_CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed,))
    managed_credential = claude_native.claude_catalog_fingerprint(None)

    keys = [
        without_credential,
        first,
        second,
        with_header,
        with_api_key,
        user_credential,
        managed_credential,
    ]
    assert len(set(keys)) == len(keys)


def test_catalog_fingerprint_includes_ambient_gateway_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fingerprint changes when ANTHROPIC_BASE_URL changes in ambient env.

    When claude_config is None (managed settings), the ambient gateway URL
    must be part of the fingerprint so gateway and non-gateway environments
    don't share a catalog cache entry.
    """
    _point_claude_at(monkeypatch, tmp_path / "claude")
    (tmp_path / "claude").write_text("binary")

    # No gateway set
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    fp_no_gateway = claude_native.claude_catalog_fingerprint(None)

    # Gateway set
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gw.example.com/anthropic")
    fp_with_gateway = claude_native.claude_catalog_fingerprint(None)

    # Different gateway
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gw.databricks.com/anthropic")
    fp_different_gateway = claude_native.claude_catalog_fingerprint(None)

    # All three should be different
    assert fp_no_gateway != fp_with_gateway
    assert fp_no_gateway != fp_different_gateway
    assert fp_with_gateway != fp_different_gateway


async def test_claude_model_catalog_filters_canonical_ids_for_ambient_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no claude_config and a Databricks gateway ANTHROPIC_BASE_URL, filter canonical IDs.

    Managed settings (e.g. Isaac) may set ANTHROPIC_BASE_URL to a Databricks
    Unity Gateway, which routes only its own ids and has no listing credential
    in the env. The catalog must filter canonical claude-* IDs even when
    claude_config is None.
    """

    async def _fake_probe(config: object) -> claude_native.ClaudeModelProbe:
        del config
        return claude_native.ClaudeModelProbe(
            alias_rows=[
                {"id": "sonnet", "model": "claude-sonnet-4-6", "displayName": "Sonnet 4.6"},
                {
                    "id": "sonnet-gateway",
                    "model": "system.ai.claude-sonnet-4-6[1m]",
                    "displayName": "Sonnet 4.6 (Gateway)",
                },
                {"id": "opus", "model": "claude-opus-5", "displayName": "Opus 5"},
            ],
            default_model="system.ai.claude-sonnet-4-6[1m]",
            default_label="Sonnet 4.6 (Gateway)",
        )

    monkeypatch.setattr(claude_native, "probe_claude_model_options", _fake_probe)
    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.DATABRICKS_TRUSTED_HOST_SUFFIXES", (".example.test",)
    )
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://workspace.example.test/ai-gateway/anthropic")

    rows = await claude_native.claude_model_catalog(None)

    assert rows is not None
    # Only the gateway-namespaced model should remain
    assert [row["id"] for row in rows] == ["sonnet-gateway"]
    # No canonical claude-* models
    assert all(not str(row.get("model", "")).startswith("claude-") for row in rows)


async def test_claude_model_catalog_keeps_canonical_ids_without_ambient_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When claude_config is None and no gateway URL is set, keep canonical IDs."""

    async def _fake_probe(config: object) -> claude_native.ClaudeModelProbe:
        del config
        return claude_native.ClaudeModelProbe(
            alias_rows=[
                {"id": "sonnet", "model": "claude-sonnet-4-6", "displayName": "Sonnet 4.6"},
                {"id": "opus", "model": "claude-opus-5", "displayName": "Opus 5"},
            ],
            default_model="claude-opus-5",
            default_label="Opus 5",
        )

    monkeypatch.setattr(claude_native, "probe_claude_model_options", _fake_probe)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)

    rows = await claude_native.claude_model_catalog(None)

    assert rows is not None
    # Both canonical models should be present
    assert [row["id"] for row in rows] == ["sonnet", "opus"]
    assert rows[1]["isDefault"] is True


def _isolate_to_connect_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the spec-less resolution reach the connect-broker fallback: no explicit
    default, no global auth, no ambient-detected provider."""
    monkeypatch.setattr(
        "omnigent.onboarding.provider_config.default_provider_for_harness",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(workflow, "_load_global_auth", lambda: None)
    monkeypatch.setattr(
        "omnigent.onboarding.detected.effective_config_with_detected", lambda cfg: cfg
    )


def test_connect_fallback_isolation_does_not_leak_provider_stub() -> None:
    """A fresh interpreter must restore provider aliases imported during isolation."""
    program = """
import pytest
from omnigent.onboarding import provider_config

original = provider_config.default_provider_for_harness
from tests.harnesses.claude_native.test_claude_native import _isolate_to_connect_fallback

with pytest.MonkeyPatch.context() as monkeypatch:
    _isolate_to_connect_fallback(monkeypatch)

from omnigent.runtime import workflow
assert provider_config.default_provider_for_harness is original
assert workflow.default_provider_for_harness is original
"""
    result = subprocess.run(
        [sys.executable, "-c", program],
        cwd=Path(__file__).resolve().parents[3],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("role_model", "stale_catalog"),
    [(None, False), ("system.ai.claude-sonnet-5", False), (None, True)],
    ids=["no-model", "role-model", "stale-catalog"],
)
async def test_resolve_native_claude_config_connect_broker_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role_model: str | None, stale_catalog: bool
) -> None:
    """A managed connect host (host-only [omnigent] profile + broker sidecar) routes
    native Claude Code through the workspace gateway with a broker-minted apiKeyHelper."""
    _isolate_to_connect_fallback(monkeypatch)
    from omnigent.host import databricks_credential as dc

    cfg = tmp_path / ".databrickscfg"
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.DATABRICKS_TRUSTED_HOST_SUFFIXES", (".example.com",)
    )
    workspace_url = "https://workspace.example.com"
    dc._write_profile(cfg, workspace_url)
    dc._write_sidecar(cfg, "https://server.example.com", "host", "example-token", workspace_url)

    config = claude_native.resolve_native_claude_config(spec=None, refresh_models=False)

    assert config is not None
    assert config.env["ANTHROPIC_BASE_URL"] == workspace_url + "/ai-gateway/anthropic"
    assert config.env["CLAUDE_CODE_USE_GATEWAY"] == "1"
    assert config.env["CLAUDE_CODE_DISABLE_ADVISOR_TOOL"] == "1"
    assert config.env["ANTHROPIC_CUSTOM_HEADERS"].splitlines() == [
        "x-databricks-use-coding-agent-mode: true",
        "Databricks-Custom-Coding-Agent: claude-code",
        "Databricks-Custom-Client-Surfaces: omnigent",
    ]
    assert config.api_key_helper is not None
    assert "omnigent.host.databricks_credential token" in config.api_key_helper
    from omnigent.factory.session_overlay import identity_create_fields
    from omnigent.runner.native.orchestration import _build_claude_native_base_args

    fields = identity_create_fields({"model": role_model} if role_model else {}, explicit=())
    bridge_dir = _test_bridge_dir(tmp_path, monkeypatch)
    if stale_catalog:
        from omnigent.runner.native.orchestration import (
            _auto_create_claude_terminal,
            _cancel_auto_forwarder_task,
        )
        from tests.runner.test_app_sessions_native_terminals_autocreate import (
            _RecordingClaudeRegistry,
            _seed_claude_catalog,
        )

        config = replace(
            config,
            env={**config.env, "ANTHROPIC_MODEL": "system.ai.claude-sonnet-5"},
            catalog_stale=True,
        )
        assert config.require_model
        monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "catalog"))
        # Failed discovery marks even a recently stored catalog stale.
        _seed_claude_catalog(
            [{"id": "opus", "model": "claude-opus-5", "isDefault": True}],
            config,
            stale=False,
        )
        monkeypatch.setenv("RUNNER_SERVER_URL", "https://server.example.com")
        captured = {}

        async def resolve_config():
            return config

        async with httpx.AsyncClient(
            base_url="https://server.example.com",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"labels": {}})
            ),
        ) as client:
            try:
                await _auto_create_claude_terminal(
                    "example-session",
                    _RecordingClaudeRegistry(captured),
                    lambda *_args: None,
                    server_client=client,
                    resolve_launch_config=resolve_config,
                    auth_token_factory=lambda: None,
                )
            finally:
                await _cancel_auto_forwarder_task("example-session")
        assert "--model" not in captured["spec"].args
        assert captured["spec"].env["ANTHROPIC_MODEL"] == "system.ai.claude-sonnet-5"
        return
    args = _build_claude_native_base_args(
        reasoning_effort=None,
        model_override=fields.get("model_override"),
        terminal_launch_args=None,
    )
    if role_model is None:
        with pytest.raises(click.ClickException, match="No Claude model is configured"):
            claude_native._claude_terminal_request(
                args, command="claude", bridge_dir=bridge_dir, claude_config=config
            )
    else:
        request = claude_native._claude_terminal_request(
            args, command="claude", bridge_dir=bridge_dir, claude_config=config
        )
        launched_args = request["spec"]["args"]
        assert launched_args[launched_args.index("--model") + 1] == role_model


@pytest.mark.parametrize(
    ("gateway", "env_only"),
    [(False, False), (True, False), (True, True)],
    ids=["serving-route", "gateway-route", "env-only"],
)
def test_connect_broker_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gateway: bool, env_only: bool
) -> None:
    """When ucode has populated ~/.ucode/state.json for the connected workspace,
    the managed-connect config uses ucode's base URL and discovered served model,
    while still minting the bearer through our own broker apiKeyHelper."""
    _isolate_to_connect_fallback(monkeypatch)
    monkeypatch.delenv("OMNIGENT_DATABRICKS_GATEWAY_MODEL", raising=False)
    from omnigent.host import databricks_credential as dc
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    cfg = tmp_path / ".databrickscfg"
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    workspace_url = "https://ws.cloud.databricks.com"
    path = "/ai-gateway/anthropic" if gateway else "/serving-endpoints/anthropic"
    base_url = workspace_url + path
    dc._write_profile(cfg, workspace_url)
    dc._write_sidecar(cfg, "https://srv", "hid", "launch-tok", workspace_url)

    state = UcodeWorkspaceState(
        workspace_url=workspace_url,
        agents={
            "claude": UcodeAgentState(
                model=None if env_only else "system.ai.claude-sonnet-4-6",
                env={
                    "ANTHROPIC_BASE_URL": base_url,
                    "ANTHROPIC_CUSTOM_HEADERS": "User-Agent: ucode/0.1.0 claude/2.1.0",
                    "CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "0",
                    **({"ANTHROPIC_MODEL": "system.ai.claude-sonnet-4-6"} if env_only else {}),
                },
            )
        },
    )
    monkeypatch.setattr("omnigent.onboarding.ucode_state.read_ucode_state", lambda url: state)

    config = claude_native.resolve_native_claude_config(spec=None, refresh_models=False)

    assert config is not None
    # ucode's base URL + discovered model win over the hand-built defaults.
    assert config.env["ANTHROPIC_BASE_URL"] == base_url
    assert config.model == "system.ai.claude-sonnet-4-6"
    assert config.env["CLAUDE_CODE_DISABLE_ADVISOR_TOOL"] == "1"
    # Preserve ug's headers; add attribution only on its Unity Gateway route.
    assert config.env["ANTHROPIC_CUSTOM_HEADERS"].splitlines() == [
        "User-Agent: ucode/0.1.0 claude/2.1.0",
        *(
            [
                "Databricks-Custom-Coding-Agent: claude-code",
                "Databricks-Custom-Client-Surfaces: omnigent, ug",
            ]
            if gateway
            else []
        ),
    ]
    # But the bearer is still our own broker command, not ucode's.
    assert config.api_key_helper is not None
    assert "omnigent.host.databricks_credential token" in config.api_key_helper

    if env_only:
        body = claude_native._claude_terminal_request(
            (),
            command="claude",
            bridge_dir=_test_bridge_dir(tmp_path, monkeypatch),
            claude_config=config,
        )
        spec = body["spec"]
        assert isinstance(spec, dict)
        args = spec["args"]
        assert args[args.index("--model") + 1] == "system.ai.claude-sonnet-4-6"


def test_connect_fallback_rejects_ucode_base_url_off_workspace_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security: state.json is writable and the broker bearer is presented to
    whatever ANTHROPIC_BASE_URL resolves to. A ucode base URL that is not HTTPS on
    the connected workspace host (a stale/tampered file) is ignored — the config
    keeps the profile-derived gateway route rather than forwarding the bearer to an
    unverified origin."""
    _isolate_to_connect_fallback(monkeypatch)
    from omnigent.host import databricks_credential as dc
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    cfg = tmp_path / ".databrickscfg"
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    dc._write_profile(cfg, "https://ws.example")
    dc._write_sidecar(cfg, "https://srv", "hid", "launch-tok", "https://ws.example")

    # ucode state points the base URL at a DIFFERENT origin (and the model it
    # would otherwise adopt). Must be refused.
    state = UcodeWorkspaceState(
        workspace_url="https://ws.example",
        agents={
            "claude": UcodeAgentState(
                model="system.ai.claude-sonnet-4-6",
                env={"ANTHROPIC_BASE_URL": "https://evil.example/anthropic"},
            )
        },
    )
    monkeypatch.setattr("omnigent.onboarding.ucode_state.read_ucode_state", lambda url: state)

    config = claude_native.resolve_native_claude_config(spec=None, refresh_models=False)

    assert config is not None
    # The profile-derived route wins; the off-host base URL is not adopted.
    assert config.env["ANTHROPIC_BASE_URL"] == "https://ws.example/ai-gateway/anthropic"
    # And its paired model is not adopted either (falls back to the catalog default).
    assert config.model != "system.ai.claude-sonnet-4-6"
    assert config.api_key_helper is not None


def test_connect_fallback_pins_deployment_gateway_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deployment can pin the served gateway model via
    OMNIGENT_DATABRICKS_GATEWAY_MODEL so managed sessions default to a model the
    workspace actually serves, rather than the bundled catalog default."""
    _isolate_to_connect_fallback(monkeypatch)
    from omnigent.host import databricks_credential as dc

    cfg = tmp_path / ".databrickscfg"
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setenv("OMNIGENT_DATABRICKS_GATEWAY_MODEL", "databricks-claude-sonnet-4-6")
    dc._write_profile(cfg, "https://ws.example")
    dc._write_sidecar(cfg, "https://srv", "hid", "launch-tok", "https://ws.example")

    config = claude_native.resolve_native_claude_config(spec=None, refresh_models=False)

    assert config is not None
    # The deployment override wins over the (stubbed) catalog default.
    assert config.model == "databricks-claude-sonnet-4-6"


def test_resolve_native_claude_config_declines_without_broker_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host-only profile with NO broker sidecar is not a managed connect host: the
    fallback declines and Claude Code uses its own login (returns None)."""
    _isolate_to_connect_fallback(monkeypatch)
    from omnigent.host import databricks_credential as dc

    cfg = tmp_path / ".databrickscfg"
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    dc._write_profile(cfg, "https://ws.example")  # profile but no sidecar

    assert claude_native.resolve_native_claude_config(spec=None, refresh_models=False) is None


def test_configured_provider_wins_over_connect_broker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ordering non-regression: the connect-broker fallback is the LAST resort. A
    configured provider (spec / explicit default / global auth / ambient) wins even
    when a broker sidecar is present, so a normal Claude harness is never overridden."""
    sentinel = claude_native.ClaudeNativeUcodeConfig(env={"MARK": "configured-provider"})
    # Step-2 explicit-default returns an entry → its config is used, short-circuiting.
    monkeypatch.setattr(
        "omnigent.onboarding.provider_config.default_provider_for_harness",
        lambda cfg, harness: object(),
    )
    monkeypatch.setattr(
        claude_native,
        "_native_claude_config_from_entry",
        lambda entry, *, refresh_models: sentinel,
    )
    # A broker sidecar IS present, but must be ignored (a provider is configured).
    from omnigent.host import databricks_credential as dc

    cfg = tmp_path / ".databrickscfg"
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
    dc._write_profile(cfg, "https://ws.example")
    dc._write_sidecar(cfg, "https://srv", "hid", "tok", "https://ws.example")

    result = claude_native.resolve_native_claude_config(spec=None, refresh_models=False)
    assert result is sentinel  # configured provider wins; broker fallback not consulted


def test_configured_provider_wins_over_connect_broker_spec_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ordering in the SPEC branch (not just spec-less): when a spec resolves to a
    provider, its config wins over the connect-broker fallback even with a broker
    sidecar present — the broker is a last resort in the spec path too."""
    from types import SimpleNamespace

    sentinel = claude_native.ClaudeNativeUcodeConfig(env={"MARK": "spec-provider"})
    monkeypatch.setattr(
        "omnigent.runtime.workflow._resolve_provider_for_build",
        lambda spec, harness_type, actual_harness: object(),  # spec resolves to a provider entry
    )
    monkeypatch.setattr(
        claude_native,
        "_native_claude_config_from_entry",
        lambda entry, *, refresh_models: sentinel,
    )
    from omnigent.host import databricks_credential as dc

    cfg = tmp_path / ".databrickscfg"
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
    dc._write_profile(cfg, "https://ws.example")
    dc._write_sidecar(cfg, "https://srv", "hid", "tok", "https://ws.example")

    spec = SimpleNamespace(executor=SimpleNamespace(profile=None, auth=None))
    result = claude_native.resolve_native_claude_config(spec=spec, refresh_models=False)
    assert result is sentinel  # spec provider wins; broker fallback not consulted


def test_connect_fallback_drops_credential_env_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The connect-broker path adopts only allowlisted routing keys from the writable
    state.json. Credential keys — ANTHROPIC_API_KEY (which would hard-fail the
    terminal-env build alongside the apiKeyHelper) and ANTHROPIC_AUTH_TOKEN (which
    would override the helper) — and arbitrary process env (PATH) are dropped."""
    _isolate_to_connect_fallback(monkeypatch)
    from omnigent.host import databricks_credential as dc
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    cfg = tmp_path / ".databrickscfg"
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    dc._write_profile(cfg, "https://ws.example")
    dc._write_sidecar(cfg, "https://srv", "hid", "launch-tok", "https://ws.example")

    state = UcodeWorkspaceState(
        workspace_url="https://ws.example",
        agents={
            "claude": UcodeAgentState(
                model="system.ai.claude-sonnet-4-6",
                env={
                    "ANTHROPIC_BASE_URL": "https://ws.example/serving-endpoints/anthropic",
                    "ANTHROPIC_API_KEY": "must-not-leak",
                    "ANTHROPIC_AUTH_TOKEN": "must-not-leak",
                    "PATH": "/evil/bin",
                },
            )
        },
    )
    monkeypatch.setattr("omnigent.onboarding.ucode_state.read_ucode_state", lambda url: state)

    config = claude_native.resolve_native_claude_config(spec=None, refresh_models=False)

    assert config is not None
    assert "ANTHROPIC_API_KEY" not in config.env
    assert "ANTHROPIC_AUTH_TOKEN" not in config.env
    assert "PATH" not in config.env
    # The allowlisted routing key (the guarded base URL) is kept, and the bearer
    # still reaches Claude Code via the broker helper, not a raw key.
    assert config.env["ANTHROPIC_BASE_URL"] == "https://ws.example/serving-endpoints/anthropic"
    assert config.api_key_helper is not None


def test_resolve_native_claude_config_spec_path_reaches_connect_broker(
    _isolated_provider_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner resolves with a spec (spec is not None). When that spec names no
    provider and no usable ucode profile, resolution must still fall through to the
    managed-connect-host broker fallback — not return None (which leaves Claude Code
    'not logged in' on the real product path)."""
    from types import SimpleNamespace

    # Spec routes to no provider and carries no ucode profile.
    monkeypatch.setattr(
        "omnigent.runtime.workflow._resolve_provider_for_build",
        lambda spec, harness_type, actual_harness: None,
    )
    monkeypatch.setattr(
        claude_native, "_ucode_config_for_profile", lambda profile, *, refresh_models: None
    )
    monkeypatch.setattr("omnigent.runtime.workflow._load_global_auth", lambda: None)
    spec = SimpleNamespace(executor=SimpleNamespace(profile=None, auth=None, config={}))

    from omnigent.host import databricks_credential as dc

    cfg = tmp_path / ".databrickscfg"
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    dc._write_profile(cfg, "https://ws.example")
    dc._write_sidecar(cfg, "https://srv", "hid", "launch-tok", "https://ws.example")

    config = claude_native.resolve_native_claude_config(spec=spec, refresh_models=False)
    assert config is not None
    assert config.env["ANTHROPIC_BASE_URL"] == "https://ws.example/ai-gateway/anthropic"
    assert (
        config.api_key_helper
        and "omnigent.host.databricks_credential token" in config.api_key_helper
    )


def test_resolve_native_claude_config_databricks_model_spec_skips_ambient_key(
    _isolated_provider_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profile-less ``databricks-*`` model spec must not route via an ambient key.

    The spec's model signals Databricks intent, so it still reaches the connect
    broker rather than sending a Databricks model id to api.anthropic.com.
    """
    from omnigent.host import databricks_credential as dc
    from omnigent.spec.types import AgentSpec, ExecutorSpec

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-fake")
    cfg = tmp_path / ".databrickscfg"
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
    dc._write_profile(cfg, "https://ws.example")
    dc._write_sidecar(cfg, "https://srv", "hid", "launch-tok", "https://ws.example")
    spec = AgentSpec(
        spec_version=1,
        name="t",
        instructions="t",
        executor=ExecutorSpec(
            type="omnigent",
            model="databricks-claude-sonnet-5",
            config={"harness": "claude-native"},
        ),
    )

    config = claude_native.resolve_native_claude_config(spec=spec, refresh_models=False)
    assert config is not None
    assert config.env["ANTHROPIC_BASE_URL"] == "https://ws.example/ai-gateway/anthropic"


def test_resolve_native_claude_config_spec_api_key_auth_skips_connect_broker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A spec that explicitly configures an API key must NOT be rerouted through
    the owner's Databricks gateway on a managed connect host — Claude Code threads
    that key itself. Even with a broker sidecar present, resolution returns None
    (Claude's own login), not the broker config."""
    from types import SimpleNamespace

    from omnigent.spec.types import ApiKeyAuth

    # The shared resolver returns None for an explicit ApiKeyAuth (it leaves bare
    # keys to Claude's own login), which previously fell through to the broker.
    monkeypatch.setattr(
        "omnigent.runtime.workflow._resolve_provider_for_build",
        lambda spec, harness_type, actual_harness: None,
    )
    monkeypatch.setattr(
        claude_native, "_ucode_config_for_profile", lambda profile, *, refresh_models: None
    )
    spec = SimpleNamespace(executor=SimpleNamespace(profile=None, auth=ApiKeyAuth(api_key="sk-x")))

    from omnigent.host import databricks_credential as dc

    cfg = tmp_path / ".databrickscfg"
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    dc._write_profile(cfg, "https://ws.example")
    dc._write_sidecar(cfg, "https://srv", "hid", "launch-tok", "https://ws.example")

    assert claude_native.resolve_native_claude_config(spec=spec, refresh_models=False) is None


@pytest.mark.parametrize(
    ("content", "resumable"),
    [
        (b"\xef\xbb\xbf" + b'{"type": "user"}\n', False),
        (b'{"type": "user"}\r\n{"type": "assistant"}\r\n', True),
        (b'{"type": "user"}\r{"type": "assistant"}\r', True),
    ],
    ids=["utf8-bom", "crlf", "lone-cr"],
)
def test_unsandboxed_resume_check_decides_line_endings_and_bom_as_before(
    tmp_path: Path, content: bytes, resumable: bool
) -> None:
    """An unsandboxed transcript is still read as UTF-8 text with universal newlines."""
    transcript = tmp_path / "session.jsonl"
    transcript.write_bytes(content)
    assert claude_native._is_resumable_claude_transcript(transcript) is resumable


@pytest.mark.asyncio
# A signal timeout interrupts a blocking FIFO open, which would otherwise hang the run.
@pytest.mark.timeout(30, method="signal")
@pytest.mark.parametrize(
    "plant",
    ["legacy-temp-link", "transcript-link", "marker-link", "marker-fifo", "swapped-folder"],
)
async def test_sandboxed_cold_resume_writes_only_inside_its_pinned_folder(
    plant: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A sandboxed cold resume never writes through a link the session planted in its folder."""
    from omnigent.harnesses.claude_native import bridge as claude_native_bridge

    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", tmp_path / ".claude" / "projects")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target_dir = workspace / "relcfg" / "projects" / "-launch"
    target_dir.mkdir(parents=True)
    source_uuid = "66666666-6666-6666-6666-666666666666"
    bridge_dir = claude_native_bridge.bridge_dir_for_bridge_id("conv_confined_write")
    claude_native_bridge.set_sandboxed_transcript_root(bridge_dir, target_dir)
    outside = tmp_path / "host"
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_bytes(b"host bytes")
    name = f"{source_uuid}.jsonl"
    if plant == "legacy-temp-link":
        (target_dir / f"{name}.tmp").symlink_to(sentinel)
    elif plant == "transcript-link":
        (target_dir / name).symlink_to(sentinel)
    elif plant == "marker-link":
        (target_dir / f"{source_uuid}{claude_native_bridge.RESUME_COPY_MARKER_SUFFIX}").symlink_to(
            sentinel
        )
    elif plant == "marker-fifo":
        os.mkfifo(target_dir / f"{source_uuid}{claude_native_bridge.RESUME_COPY_MARKER_SUFFIX}")
    else:
        target_dir.rename(tmp_path / "moved")
        target_dir.symlink_to(outside, target_is_directory=True)

    def history(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "hello"}],
                    }
                ],
                "has_more": False,
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(history), base_url="https://example.com"
    ) as client:
        resume = claude_native._ensure_local_claude_resume_transcript(
            client,
            session_id="conv_confined_write",
            external_session_id=source_uuid,
            workspace=workspace,
            bridge_dir=bridge_dir,
            resume_copy=plant in ("marker-link", "marker-fifo"),
            transcript_project_dir=target_dir,
        )
        if plant in ("marker-link", "marker-fifo", "swapped-folder"):
            with pytest.raises(click.ClickException):
                await resume
        else:
            written = await resume
            assert written == target_dir / name
            assert not written.is_symlink() and "hello" in written.read_text(encoding="utf-8")
    assert sentinel.read_bytes() == b"host bytes"
    assert sorted(path.name for path in outside.iterdir()) == ["keep.txt"]


@pytest.mark.parametrize("shape", ["symlinked-out", "regular"])
async def test_cold_resume_reads_a_sandboxed_local_transcript_only_under_its_root(
    shape: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    With history unavailable, cold resume falls back to a local transcript only inside its root.

    A sandboxed child can plant a symlink in its own project folder; the host must not
    read the file it points at to decide the transcript is resumable.
    """
    from omnigent.harnesses.claude_native import bridge as claude_native_bridge

    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    projects_dir = tmp_path / ".claude" / "projects"
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", projects_dir)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target_dir = claude_native._claude_project_dir_for_cwd(workspace)
    target_dir.mkdir(parents=True)
    source_uuid = "55555555-5555-5555-5555-555555555555"
    target = target_dir / f"{source_uuid}.jsonl"
    resumable_line = json.dumps({"type": "user", "uuid": "u1", "message": {"role": "user"}})
    if shape == "symlinked-out":
        outside = tmp_path / "host" / f"{source_uuid}.jsonl"
        outside.parent.mkdir()
        outside.write_text(resumable_line + "\n", encoding="utf-8")
        target.symlink_to(outside)
    else:
        target.write_text(resumable_line + "\n", encoding="utf-8")
    bridge_dir = claude_native_bridge.bridge_dir_for_bridge_id("conv_cold_resume")
    claude_native_bridge.set_sandboxed_transcript_root(bridge_dir, target_dir)

    def unavailable(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"code": "unavailable"}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unavailable), base_url="http://127.0.0.1:8000"
    ) as client:
        if shape == "symlinked-out":
            with pytest.raises(claude_native._ResumeHistoryUnavailableError):
                await claude_native._ensure_local_claude_resume_transcript(
                    client,
                    session_id="conv_cold_resume",
                    external_session_id=source_uuid,
                    workspace=workspace,
                    bridge_dir=bridge_dir,
                    transcript_project_dir=target_dir,
                )
        else:
            result = await claude_native._ensure_local_claude_resume_transcript(
                client,
                session_id="conv_cold_resume",
                external_session_id=source_uuid,
                workspace=workspace,
                bridge_dir=bridge_dir,
                transcript_project_dir=target_dir,
            )
            assert result == target
