"""A pinned claude-sdk session keeps only Omnigent's MCP server, whatever the host config names."""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from omnigent.inner.claude_sdk_harness import _resolve_mcp_inherit
from omnigent.mcp_disabled_servers import apply_claude_settings, claude_loaded_anyway
from omnigent.mcp_inheritance import OMNIGENT_SERVER, McpInheritance
from tests._helpers.mcp_disabled_servers import isolate_claude_settings, write_mcp_inheritance

_PINNED = McpInheritance(inherit=False)
_HOST_SERVERS = ("slack", "gmail", "github", "jira")


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A host whose Claude config names MCP servers of its own, and whose project is isolated."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "omnigent"))
    project = isolate_claude_settings(monkeypatch, tmp_path / "claude")
    servers = {
        name: {"type": "http", "url": f"https://{name}.example.com/mcp"} for name in _HOST_SERVERS
    }
    config = tmp_path / "claude" / "claude-config" / ".claude.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"mcpServers": servers}))
    return project


def _allowed_names(settings_json: str | None) -> list[str]:
    assert settings_json is not None
    allowed = json.loads(settings_json).get("allowedMcpServers", [])
    return [entry["serverName"] for entry in allowed]


def test_a_pinned_launch_allows_only_omnigent_on_a_host_with_its_own_servers(host: Path) -> None:
    settings = apply_claude_settings(
        "{}",
        executor="claude-sdk",
        active_harnesses=None,
        cwd=host,
        inheritance=_PINNED,
    )

    assert _allowed_names(settings) == [OMNIGENT_SERVER]


def test_the_pin_overrides_the_users_allow_list(host: Path) -> None:
    write_mcp_inheritance({"inherit": False, "allow": ["slack"]})

    settings = apply_claude_settings(
        "{}", executor="claude-sdk", active_harnesses=None, cwd=host, inheritance=_PINNED
    )

    assert _allowed_names(settings) == [OMNIGENT_SERVER]


def test_an_unpinned_launch_keeps_the_users_configuration(host: Path) -> None:
    # The control: without the pin, the user's own configuration decides what loads.
    settings = apply_claude_settings("{}", executor="claude-sdk", active_harnesses=None, cwd=host)

    assert settings == "{}"


def test_a_pinned_launch_flags_every_host_server_that_loads(host: Path) -> None:
    loaded = (*_HOST_SERVERS, OMNIGENT_SERVER)

    assert set(claude_loaded_anyway(loaded, active_harnesses=None, inheritance=_PINNED)) == set(
        _HOST_SERVERS
    )
    assert claude_loaded_anyway(loaded, active_harnesses=None) == ()


def test_the_executor_built_for_a_pinned_spec_holds_the_pin() -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    with (
        patch.dict("os.environ"),
        patch("omnigent.inner.claude_sdk_executor._find_system_claude", return_value=None),
    ):
        os.environ.pop("OMNIGENT_CLAUDE_CODE_ENTRYPOINT", None)
        assert ClaudeSDKExecutor(mcp_inherit=False)._mcp_inheritance == _PINNED
        assert ClaudeSDKExecutor()._mcp_inheritance is None


@pytest.mark.parametrize(
    ("value", "inherits"),
    [(None, True), ("", True), ("true", True), ("false", False), (" FALSE ", False)],
)
def test_the_harness_pins_only_on_an_explicit_false(
    monkeypatch: pytest.MonkeyPatch, value: str | None, inherits: bool
) -> None:
    if value is None:
        monkeypatch.delenv("HARNESS_CLAUDE_SDK_MCP_INHERIT", raising=False)
    else:
        monkeypatch.setenv("HARNESS_CLAUDE_SDK_MCP_INHERIT", value)

    assert _resolve_mcp_inherit() is inherits


def test_the_runner_hands_a_pinned_spec_its_pin_in_the_launch_environment() -> None:
    from omnigent.runtime.workflow import _build_claude_sdk_spawn_env
    from omnigent.spec import load

    bundle = Path(__file__).parents[2] / "omnigent" / "resources" / "assistant" / "bundle"
    pinned = load(bundle)
    unpinned = dataclasses.replace(pinned, mcp_inherit=True)

    assert _build_claude_sdk_spawn_env(pinned).get("HARNESS_CLAUDE_SDK_MCP_INHERIT") == "false"
    assert "HARNESS_CLAUDE_SDK_MCP_INHERIT" not in _build_claude_sdk_spawn_env(unpinned)
