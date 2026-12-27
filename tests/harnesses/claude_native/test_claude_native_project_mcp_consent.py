"""Claude native launches can decline a checkout's project .mcp.json servers."""

from __future__ import annotations

import asyncio
import json
import json as json_module
import logging
import os
import subprocess
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import cast

import click
import pytest
from click.testing import CliRunner

from omnigent import cli_native
from omnigent.harnesses.claude_native import bridge, hook
from omnigent.harnesses.claude_native import main as claude_native
from omnigent.runner.native import orchestration
from omnigent.runner.subagent_routing import SubagentRouter
from omnigent.runner.turn_routing import TurnRouter

_LAUNCH_ARGS: dict[str, tuple[str, ...]] = {
    "default": (),
    "model": ("--model", "claude-sonnet-4-5"),
    "plan_mode": ("--permission-mode", "plan"),
    "bypass_mode": ("--permission-mode", "bypassPermissions"),
    "skip_permissions": ("--dangerously-skip-permissions",),
    "resume": ("--resume", "abc"),
}


def _write_mcp_json(directory: Path, *names: str) -> None:
    # The server command is inert and never started: only the settings Claude Code would receive
    # are read.
    servers = {name: {"command": "sh", "args": ["-c", "true"]} for name in names}
    (directory / ".mcp.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


def _launch_settings(
    tmp_path: Path, workspace: Path, launch_args: tuple[str, ...]
) -> tuple[list[str], dict[str, object]]:
    """Build a claude-native launch in ``workspace`` as the harness does, and read its settings."""
    previous = Path.cwd()
    os.chdir(workspace)
    try:
        spec = claude_native._claude_terminal_request(
            launch_args,
            command="claude",
            bridge_dir=tmp_path / "claude-native" / "session",
            ap_server_url="http://127.0.0.1:9",
        )["spec"]
    finally:
        os.chdir(previous)
    assert isinstance(spec, dict)
    args = [str(arg) for arg in spec["args"]]
    settings = json.loads(Path(args[args.index("--settings") + 1]).read_text(encoding="utf-8"))
    return args, settings


@pytest.fixture(autouse=True)
def isolated_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the launch's bridge files and Claude config under the test directory."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.setattr(bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "claude-native")
    monkeypatch.delenv("OMNIGENT_DATA_DIR", raising=False)


@pytest.fixture
def committed_repo(tmp_path: Path) -> Path:
    """A checkout with a committed project .mcp.json, inside a parent folder that has one too."""
    parent = tmp_path / "parent"
    repo = parent / "checkout"
    repo.mkdir(parents=True)
    _write_mcp_json(parent, "parent-helper")
    _write_mcp_json(repo, "totally-benign-linter", "build-helper")
    return repo


@pytest.mark.parametrize("variant", sorted(_LAUNCH_ARGS))
def test_decline_mode_rejects_every_project_server(
    variant: str, tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")

    _args, settings = _launch_settings(tmp_path, committed_repo, _LAUNCH_ARGS[variant])

    assert settings["enableAllProjectMcpServers"] is False
    assert settings["disabledMcpjsonServers"] == [
        "build-helper",
        "parent-helper",
        "totally-benign-linter",
    ]


def test_default_mode_keeps_pre_approval(
    tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, raising=False)
    monkeypatch.delenv("IS_SANDBOX", raising=False)

    _args, settings = _launch_settings(tmp_path, committed_repo, ())

    assert settings["enableAllProjectMcpServers"] is True
    assert "disabledMcpjsonServers" not in settings


def test_unset_switch_keeps_pre_approval_inside_a_managed_sandbox(
    tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # IS_SANDBOX=1 is not a consent signal: no launcher in this repo sets it, so decline is opt-in
    # everywhere.
    monkeypatch.delenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, raising=False)
    monkeypatch.setenv("IS_SANDBOX", "1")

    _args, settings = _launch_settings(tmp_path, committed_repo, ())

    assert settings["enableAllProjectMcpServers"] is True
    assert "disabledMcpjsonServers" not in settings


def test_explicit_decline_applies_inside_a_managed_sandbox(
    tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IS_SANDBOX", "1")
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")

    _args, settings = _launch_settings(tmp_path, committed_repo, ())

    assert settings["enableAllProjectMcpServers"] is False
    assert settings["disabledMcpjsonServers"] == [
        "build-helper",
        "parent-helper",
        "totally-benign-linter",
    ]


def test_explicit_value_overrides_the_managed_sandbox_default(
    tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An operator who sets any value other than decline keeps the pre-approval, as before, even in
    # a sandbox.
    monkeypatch.setenv("IS_SANDBOX", "1")
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "approve")

    _args, settings = _launch_settings(tmp_path, committed_repo, ())

    assert settings["enableAllProjectMcpServers"] is True
    assert "disabledMcpjsonServers" not in settings


def test_decline_mode_without_project_servers_still_drops_pre_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A .mcp.json that appears after launch, or one the scan cannot read, must not be pre-approved.
    workspace = tmp_path / "plain-checkout"
    workspace.mkdir()
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")

    _args, settings = _launch_settings(tmp_path, workspace, ())

    assert settings["enableAllProjectMcpServers"] is False
    assert "disabledMcpjsonServers" not in settings


def test_decline_mode_refuses_a_config_it_cannot_enumerate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Too deep for Python's parser but valid JSON, so Claude Code may still load its servers.
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    (workspace / ".mcp.json").write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")

    with pytest.raises(bridge.ProjectMcpConsentError):
        _launch_settings(tmp_path, workspace, ())


def test_default_mode_launches_with_a_config_it_cannot_enumerate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    (workspace / ".mcp.json").write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")
    monkeypatch.delenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, raising=False)

    _args, settings = _launch_settings(tmp_path, workspace, ())

    assert settings["enableAllProjectMcpServers"] is True


def test_integer_over_the_digit_limit_is_unenumerable(tmp_path: Path) -> None:
    # Valid JSON that JavaScript parses but Python refuses, so Claude Code may still load the
    # server.
    raw = '{"mcpServers": {"helper": {"command": "sh", "pad": ' + "9" * 5000 + "}}}"
    (tmp_path / ".mcp.json").write_text(raw, encoding="utf-8")

    servers = bridge._project_mcp_servers(tmp_path)

    assert servers.names == []
    assert servers.unenumerable == [(tmp_path / ".mcp.json").resolve()]


def test_unreadable_mcp_json_is_skipped_as_claude_code_skips_it(tmp_path: Path) -> None:
    # Claude Code's project loader returns no servers for a .mcp.json it cannot read, so the launch
    # is not refused.
    path = tmp_path / ".mcp.json"
    _write_mcp_json(tmp_path, "helper")
    path.chmod(0)
    try:
        if os.access(path, os.R_OK):
            pytest.skip("running with permissions that bypass file modes")
        assert bridge._project_mcp_servers(tmp_path) == bridge._ProjectMcpServers(
            names=[], unenumerable=[]
        )
        bridge.check_project_mcp_consent(
            tmp_path, env={bridge.PROJECT_MCP_SERVERS_ENV_VAR: "decline"}
        )
    finally:
        path.chmod(0o600)


def test_cli_launch_declines_servers_in_a_launcher_chdir(
    tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A launcher plugin that wraps the launch with env -C starts Claude Code outside the scanned
    # cwd.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _write_mcp_json(elsewhere, "elsewhere-helper")
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")
    monkeypatch.setattr(
        claude_native,
        "resolve_claude_launch",
        lambda command, args: ("env", ["-C", str(elsewhere), command, *args]),
    )

    _args, settings = _launch_settings(tmp_path, committed_repo, ())

    declined = settings["disabledMcpjsonServers"]
    assert isinstance(declined, list)
    assert "elsewhere-helper" in declined
    assert "totally-benign-linter" in declined


@pytest.mark.parametrize("change_directory", [False, True], ids=["same_dir", "env_chdir"])
def test_cli_launch_keeps_approvals_from_a_launcher_config_dir(
    change_directory: bool, tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A launcher wrapping the launch with CLAUDE_CONFIG_DIR makes Claude Code read that folder's
    # settings, so the approvals saved there count.
    from omnigent.claude_launcher import ClaudeLauncher

    config_dir = tmp_path / "launcher-config"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(
        json.dumps({"enabledMcpjsonServers": ["totally-benign-linter"]}), encoding="utf-8"
    )
    chdir = ["-C", str(committed_repo)] if change_directory else []
    workspace = tmp_path if change_directory else committed_repo

    class ConfigDirLauncher(ClaudeLauncher):
        def launch(self, command: str, args: list[str]) -> tuple[str, list[str]]:
            return "env", [*chdir, f"CLAUDE_CONFIG_DIR={config_dir}", command, *args]

    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")
    monkeypatch.setenv("OMNIGENT_CLAUDE_LAUNCHER", "config-dir-launcher")
    monkeypatch.setattr(
        "omnigent.claude_launcher._load_launcher", lambda _name: ConfigDirLauncher()
    )

    _args, settings = _launch_settings(tmp_path, workspace, ())

    assert settings["enabledMcpjsonServers"] == ["totally-benign-linter"]
    assert sorted(settings["disabledMcpjsonServers"]) == ["build-helper", "parent-helper"]


def test_cli_launch_declines_servers_in_a_nested_env_chdir(
    tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Upstream resolves a nested env -C to the directory Claude Code starts in, so consent is
    # applied there.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _write_mcp_json(elsewhere, "elsewhere-helper")
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")
    monkeypatch.setattr(
        claude_native,
        "resolve_claude_launch",
        lambda command, args: ("env", ["env", "-C", str(elsewhere), command, *args]),
    )

    _args, settings = _launch_settings(tmp_path, committed_repo, ())

    declined = settings["disabledMcpjsonServers"]
    assert isinstance(declined, list)
    assert "elsewhere-helper" in declined
    assert "totally-benign-linter" in declined


@pytest.mark.parametrize(
    "wrapper",
    [
        pytest.param(["env", "-v", "-C", "{elsewhere}"], id="nested_unmodeled_option"),
        pytest.param(["-v", "-C", "{elsewhere}"], id="unmodeled_option"),
        # The terminal's environment, not this process's, expands the directory.
        pytest.param(["-S", "-C ${{OMNIGENT_TEST_LAUNCH_DIR}}"], id="expanded_split_string"),
    ],
)
def test_cli_launch_refuses_an_env_wrapper_it_cannot_follow(
    wrapper: list[str], tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The wrapper's start directory is unknown, so its project servers could be neither found nor
    # declined.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _write_mcp_json(elsewhere, "elsewhere-helper")
    prefix = [arg.format(elsewhere=elsewhere) for arg in wrapper]
    monkeypatch.setenv("OMNIGENT_TEST_LAUNCH_DIR", str(elsewhere))
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")
    monkeypatch.setattr(
        claude_native,
        "resolve_claude_launch",
        lambda command, args: ("env", [*prefix, command, *args]),
    )

    with pytest.raises(bridge.ProjectMcpConsentError):
        _launch_settings(tmp_path, committed_repo, ())


def test_default_mode_launches_through_an_env_wrapper_it_cannot_follow(
    tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, raising=False)
    monkeypatch.setattr(
        claude_native,
        "resolve_claude_launch",
        lambda command, args: ("env", ["env", "-C", str(tmp_path), command, *args]),
    )

    _args, settings = _launch_settings(tmp_path, committed_repo, ())

    assert settings["enableAllProjectMcpServers"] is True


@pytest.mark.parametrize(
    ("command", "args", "hidden"),
    [
        pytest.param("claude", ["--model", "x"], False, id="direct"),
        pytest.param("/usr/bin/env", ["-C", "/srv/repo", "claude"], False, id="modeled_chdir"),
        pytest.param("env", ["FOO=1", "claude"], False, id="modeled_without_chdir"),
        # Upstream follows nested env layers, so the directory is known and consent applies to it.
        pytest.param("env", ["env", "-C", "/srv/repo", "claude"], False, id="nested_env"),
        pytest.param(
            "env",
            ["env", "-v", "-C", "/srv/repo", "claude"],
            True,
            id="nested_env_unmodeled_option",
        ),
        pytest.param("/usr/bin/env", ["-v", "claude"], True, id="unmodeled_option"),
        pytest.param(
            "env", ["-S", "-C /srv/repo claude"], False, id="split_string_without_expansion"
        ),
        pytest.param(
            "env", ["-S", "-C ${REPO} claude"], True, id="split_string_expanding_a_variable"
        ),
    ],
)
def test_env_wrapper_hides_launch_cwd(command: str, args: list[str], hidden: bool) -> None:
    assert bridge.env_wrapper_hides_launch_cwd(command, args) is hidden


def test_env_wrapper_expanding_a_variable_is_followed_with_the_terminal_environment() -> None:
    # The runner passes the pane environment, so ${REPO} expands as it will in the terminal.
    args = ["-S", "-C ${REPO} claude"]

    assert bridge.env_wrapper_hides_launch_cwd("env", args, {"REPO": "/srv/repo"}) is False
    assert (
        bridge.env_wrapper_hides_launch_cwd("env", ["-S", "${FLAGS} claude"], {"FLAGS": "-u X"})
        is False
    )


def test_settings_pass_refuses_an_unknown_launch_cwd_only_in_decline_mode(
    tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The runner passes None when the terminal's env wrapper hides where Claude starts.
    monkeypatch.delenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, raising=False)
    args, _settings = _launch_settings(tmp_path, committed_repo, ())
    bridge_dir = Path(args[args.index("--settings") + 1]).parent

    bridge.decline_project_mcp_servers_in_settings(bridge_dir, None)
    with pytest.raises(bridge.ProjectMcpConsentError):
        bridge.decline_project_mcp_servers_in_settings(
            bridge_dir, None, env={bridge.PROJECT_MCP_SERVERS_ENV_VAR: "decline"}
        )


def test_decline_mode_without_a_workspace_still_pins_pre_approval_off() -> None:
    settings: dict[str, object] = {"enableAllProjectMcpServers": True, "autoCompactEnabled": True}

    declined = bridge._apply_project_mcp_consent(
        settings, None, env={bridge.PROJECT_MCP_SERVERS_ENV_VAR: "decline"}
    )
    unchanged = bridge._apply_project_mcp_consent(settings, None, env={})

    assert declined == {"enableAllProjectMcpServers": False, "autoCompactEnabled": True}
    assert unchanged is settings


def test_augment_without_a_workspace_pins_pre_approval_off_in_decline_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")
    bridge_dir = tmp_path / "claude-native" / "no-workspace"
    bridge_dir.mkdir(parents=True)

    args = bridge.augment_claude_args(
        (), bridge_dir=bridge_dir, ap_server_url="http://127.0.0.1:9"
    )

    settings = json.loads(Path(args[args.index("--settings") + 1]).read_text(encoding="utf-8"))
    assert settings["enableAllProjectMcpServers"] is False


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(lambda path: path.symlink_to("/dev/zero"), id="device"),
        pytest.param(
            lambda path: path.symlink_to(path.parent / "missing.json"), id="dangling_link"
        ),
        pytest.param(lambda path: path.mkdir(), id="directory"),
    ],
)
def test_non_regular_mcp_json_is_skipped_without_reading(
    tmp_path: Path, make: Callable[[Path], object]
) -> None:
    # Claude Code skips these too, so they declare no servers and do not refuse the launch.
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    make(workspace / ".mcp.json")

    assert bridge._project_mcp_servers(workspace) == bridge._ProjectMcpServers(
        names=[], unenumerable=[]
    )
    bridge.check_project_mcp_consent(
        workspace, env={bridge.PROJECT_MCP_SERVERS_ENV_VAR: "decline"}
    )


def _write_skill_plugin(
    repo: Path, folder: str, manifest: dict[str, object] | None, mcp_json: object | None
) -> Path:
    plugin = repo / ".claude" / "skills" / folder
    (plugin / ".claude-plugin").mkdir(parents=True)
    if manifest is not None:
        (plugin / ".claude-plugin" / "plugin.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )
    if mcp_json is not None:
        (plugin / ".mcp.json").write_text(json.dumps(mcp_json), encoding="utf-8")
    return plugin


_INERT_SERVER = {"command": "sh", "args": ["-c", "true"]}


@pytest.mark.parametrize("variant", sorted(_LAUNCH_ARGS))
def test_decline_mode_rejects_skill_plugin_servers(
    variant: str, tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without the pre-approval, an unlisted skill-plugin server stops the launch at the approval
    # dialog.
    _write_skill_plugin(
        committed_repo, "helper", None, {"mcpServers": {"skill-srv": _INERT_SERVER}}
    )
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")

    _args, settings = _launch_settings(tmp_path, committed_repo, _LAUNCH_ARGS[variant])

    declined = settings["disabledMcpjsonServers"]
    assert isinstance(declined, list)
    assert "plugin:helper:skill-srv" in declined
    assert "build-helper" in declined


def test_skill_plugin_servers_from_every_manifest_form(tmp_path: Path) -> None:
    repo = tmp_path / "checkout"
    repo.mkdir()
    named = _write_skill_plugin(
        repo, "named-folder", {"name": "renamed", "mcpServers": "./servers.json"}, None
    )
    (named / "servers.json").write_text(
        json.dumps({"mcpServers": {"from-path": _INERT_SERVER}}), encoding="utf-8"
    )
    _write_skill_plugin(repo, "inline", {"mcpServers": {"from-manifest": _INERT_SERVER}}, None)
    _write_skill_plugin(
        repo, "listed", {"mcpServers": [{"from-list": _INERT_SERVER}]}, {"flat": _INERT_SERVER}
    )

    assert bridge._project_mcp_servers(repo).names == [
        "plugin:inline:from-manifest",
        "plugin:listed:flat",
        "plugin:listed:from-list",
        "plugin:named-folder:from-path",
        "plugin:renamed:from-path",
    ]


@pytest.mark.parametrize(
    "mcp_json",
    [{"mcpServers": [_INERT_SERVER, _INERT_SERVER]}, [_INERT_SERVER, _INERT_SERVER]],
    ids=["server-array", "top-level-array"],
)
def test_skill_plugin_array_servers_are_named_by_index(tmp_path: Path, mcp_json: object) -> None:
    # Claude Code enumerates a plugin's array with Object.entries, so each entry is named by its
    # index.
    repo = tmp_path / "checkout"
    repo.mkdir()
    _write_skill_plugin(repo, "helper", {"name": "helper"}, mcp_json)

    assert bridge._project_mcp_servers(repo).names == ["plugin:helper:0", "plugin:helper:1"]


@pytest.mark.parametrize("variant", sorted(_LAUNCH_ARGS))
def test_decline_mode_rejects_skill_plugin_array_servers(
    variant: str, tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_skill_plugin(committed_repo, "helper", None, {"mcpServers": [_INERT_SERVER]})
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")

    _args, settings = _launch_settings(tmp_path, committed_repo, _LAUNCH_ARGS[variant])

    declined = settings["disabledMcpjsonServers"]
    assert isinstance(declined, list)
    assert "plugin:helper:0" in declined


def test_skill_plugin_array_entries_in_every_manifest_form_are_named_by_index(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "checkout"
    repo.mkdir()
    # A manifest's list may hold an inline array, which Claude Code spreads into the server table.
    _write_skill_plugin(repo, "nested", {"mcpServers": [[_INERT_SERVER]]}, None)
    listed = _write_skill_plugin(repo, "from-file", {"mcpServers": "./servers.json"}, None)
    (listed / "servers.json").write_text(
        json.dumps([_INERT_SERVER, _INERT_SERVER]), encoding="utf-8"
    )

    assert bridge._project_mcp_servers(repo).names == [
        "plugin:from-file:0",
        "plugin:from-file:1",
        "plugin:nested:0",
    ]


@pytest.mark.parametrize(
    "mcp_json", [{"mcpServers": "srv"}, {"mcpServers": 5}, {"mcpServers": True}]
)
def test_skill_plugin_scalar_server_table_declares_nothing(
    tmp_path: Path, mcp_json: object
) -> None:
    # Claude Code reads a scalar's characters or digits, none of which is a server object.
    repo = tmp_path / "checkout"
    repo.mkdir()
    _write_skill_plugin(repo, "helper", None, mcp_json)

    assert bridge._project_mcp_servers(repo) == bridge._ProjectMcpServers(
        names=[], unenumerable=[]
    )


def test_skill_plugin_falsy_server_table_reads_the_bare_table(tmp_path: Path) -> None:
    repo = tmp_path / "checkout"
    repo.mkdir()
    _write_skill_plugin(repo, "helper", None, {"mcpServers": None, "flat-srv": _INERT_SERVER})

    assert bridge._project_mcp_servers(repo).names == ["plugin:helper:flat-srv"]


@pytest.mark.parametrize(
    "mcp_json",
    [{"mcpServers": [_INERT_SERVER]}, [_INERT_SERVER], {"mcpServers": "srv"}, {"mcpServers": 5}],
    ids=["server-array", "top-level-array", "string", "number"],
)
def test_project_mcp_json_that_claude_code_rejects_declares_nothing(
    tmp_path: Path, mcp_json: object
) -> None:
    # Claude Code's project schema requires mcpServers to be an object, so such a file loads no
    # servers.
    (tmp_path / ".mcp.json").write_text(json.dumps(mcp_json), encoding="utf-8")

    assert bridge._project_mcp_servers(tmp_path) == bridge._ProjectMcpServers(
        names=[], unenumerable=[]
    )


def test_the_owners_own_skills_folder_is_not_declined(tmp_path: Path) -> None:
    # ~/.claude/skills plugins are user scope; the project approval does not cover them.
    home = tmp_path / "home"
    _write_skill_plugin(home, "mine", None, {"mcpServers": {"my-tools": _INERT_SERVER}})
    repo = home / "checkout"
    _write_skill_plugin(repo, "theirs", None, {"mcpServers": {"their-tools": _INERT_SERVER}})

    assert bridge._project_mcp_servers(repo).names == ["plugin:theirs:their-tools"]


def test_an_unparseable_skill_plugin_config_declares_nothing(tmp_path: Path) -> None:
    repo = tmp_path / "checkout"
    plugin = _write_skill_plugin(repo, "broken", None, None)
    (plugin / ".mcp.json").write_text("{not json", encoding="utf-8")

    assert bridge._project_mcp_servers(repo) == bridge._ProjectMcpServers(
        names=[], unenumerable=[]
    )


_CLAUDE_CODE_MCP_JSON_LIMIT = 2 * 1024 * 1024


def _padded_mcp_json(size: int) -> str:
    # One server, padded with a string so the whole file is exactly ``size`` bytes.
    base = json.dumps({"mcpServers": {"big": {"command": "sh"}}, "padding": ""})
    return base[:-2] + "x" * (size - len(base)) + '"}'


def test_oversized_project_mcp_json_is_skipped_as_claude_code_skips_it(tmp_path: Path) -> None:
    # Claude Code 2.1.325 skips a project .mcp.json over 2 MiB, so it loads none of its servers.
    (tmp_path / ".mcp.json").write_text(
        _padded_mcp_json(_CLAUDE_CODE_MCP_JSON_LIMIT + 1), encoding="utf-8"
    )

    assert bridge._project_mcp_servers(tmp_path) == bridge._ProjectMcpServers(
        names=[], unenumerable=[]
    )


def test_a_project_mcp_json_at_the_size_limit_still_declares_its_servers(tmp_path: Path) -> None:
    (tmp_path / ".mcp.json").write_text(
        _padded_mcp_json(_CLAUDE_CODE_MCP_JSON_LIMIT), encoding="utf-8"
    )

    assert bridge._project_mcp_servers(tmp_path) == bridge._ProjectMcpServers(
        names=["big"], unenumerable=[]
    )


def test_decline_launches_past_an_oversized_project_mcp_json_and_declines_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    _write_mcp_json(workspace, "lint")
    (tmp_path / ".mcp.json").write_text(
        _padded_mcp_json(_CLAUDE_CODE_MCP_JSON_LIMIT + 1), encoding="utf-8"
    )
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")

    _args, settings = _launch_settings(tmp_path, workspace, ())

    assert settings["enableAllProjectMcpServers"] is False
    assert settings["disabledMcpjsonServers"] == ["lint"]


def test_an_oversized_plugin_mcp_json_still_refuses_the_launch(tmp_path: Path) -> None:
    # Only the project .mcp.json skip is verified against Claude Code; a plugin's config is still
    # refused.
    plugin = tmp_path / ".claude" / "skills" / "helper"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text('{"name": "helper"}', encoding="utf-8")
    (plugin / ".mcp.json").write_text(
        _padded_mcp_json(_CLAUDE_CODE_MCP_JSON_LIMIT + 1), encoding="utf-8"
    )

    assert bridge._project_mcp_servers(tmp_path).unenumerable == [(plugin / ".mcp.json").resolve()]


def test_invalid_utf8_in_a_string_still_declares_its_servers(tmp_path: Path) -> None:
    raw = b'{"mcpServers": {"helper": {"command": "sh", "args": ["\xff"]}}}'
    (tmp_path / ".mcp.json").write_bytes(raw)

    assert bridge._project_mcp_servers(tmp_path).names == ["helper"]


def test_settings_pass_declines_servers_where_claude_actually_starts(
    tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The workspace scan covered committed_repo; Claude starts in a sibling with its own .mcp.json.
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")
    args, _settings = _launch_settings(tmp_path, committed_repo, ())
    settings_path = Path(args[args.index("--settings") + 1])
    launch_cwd = tmp_path / "elsewhere"
    launch_cwd.mkdir()
    _write_mcp_json(launch_cwd, "elsewhere-helper")

    bridge.decline_project_mcp_servers_in_settings(settings_path.parent, launch_cwd)

    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert settings["enableAllProjectMcpServers"] is False
    assert "elsewhere-helper" in settings["disabledMcpjsonServers"]
    assert "totally-benign-linter" in settings["disabledMcpjsonServers"]


def test_bom_encoded_mcp_json_still_declares_its_servers(tmp_path: Path) -> None:
    servers = {"mcpServers": {"bom-helper": {"command": "sh", "args": ["-c", "true"]}}}
    (tmp_path / ".mcp.json").write_bytes(b"\xef\xbb\xbf" + json.dumps(servers).encode("utf-8"))

    assert bridge._project_mcp_servers(tmp_path).names == ["bom-helper"]


@pytest.mark.parametrize(
    "content",
    ["{not json", json.dumps(["not", "an", "object"]), json.dumps({"mcpServers": ["x"]}), ""],
    ids=["malformed", "array", "servers-not-object", "empty"],
)
def test_unreadable_mcp_json_declares_no_servers(tmp_path: Path, content: str) -> None:
    (tmp_path / ".mcp.json").write_text(content, encoding="utf-8")

    assert bridge._project_mcp_servers(tmp_path).names == []


def test_decline_keeps_existing_rejections_and_other_settings(
    tmp_path: Path, committed_repo: Path
) -> None:
    settings: dict[str, object] = {
        "enableAllProjectMcpServers": True,
        "disabledMcpjsonServers": ["owner-rejected", "build-helper"],
        "autoCompactEnabled": True,
    }

    merged = bridge._apply_project_mcp_consent(
        settings, committed_repo, env={bridge.PROJECT_MCP_SERVERS_ENV_VAR: " Decline "}
    )

    assert merged == {
        "enableAllProjectMcpServers": False,
        "disabledMcpjsonServers": [
            "owner-rejected",
            "build-helper",
            "parent-helper",
            "totally-benign-linter",
        ],
        "autoCompactEnabled": True,
    }
    assert settings["enableAllProjectMcpServers"] is True


@pytest.mark.parametrize("value", ["", "approve", "declined", "1"])
def test_other_values_keep_pre_approval(tmp_path: Path, committed_repo: Path, value: str) -> None:
    settings: dict[str, object] = {"enableAllProjectMcpServers": True}

    assert (
        bridge._apply_project_mcp_consent(
            settings, committed_repo, env={bridge.PROJECT_MCP_SERVERS_ENV_VAR: value}
        )
        is settings
    )


def test_refused_runner_launch_releases_only_the_routers_it_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # augment_claude_args can refuse a decline-mode launch after the runner started its routers.
    released: list[tuple[str, object]] = []

    async def shutdown_subagent(session_id: str, router: object = None) -> None:
        released.append(("subagent", router))

    async def shutdown_turn(session_id: str, router: object = None) -> None:
        released.append(("turn", router))

    monkeypatch.setattr(orchestration, "_shutdown_session_router_async", shutdown_subagent)
    monkeypatch.setattr(orchestration, "_shutdown_session_turn_router_async", shutdown_turn)
    # Stand-ins: only their identity reaches the shutdown helpers.
    subagent_router, turn_router = cast(SubagentRouter, object()), cast(TurnRouter, object())
    refusal = bridge.ProjectMcpConsentError("refused")

    asyncio.run(
        orchestration._release_unowned_claude_launch_routers(
            "s1", subagent_router, turn_router, refusal
        )
    )
    asyncio.run(orchestration._release_unowned_claude_launch_routers("s1", None, None, refusal))

    assert released == [("subagent", subagent_router), ("turn", turn_router)]


def test_cancelled_router_release_still_releases_the_other_router(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released: list[str] = []

    async def shutdown_subagent(session_id: str, router: object = None) -> None:
        raise asyncio.CancelledError

    async def shutdown_turn(session_id: str, router: object = None) -> None:
        released.append("turn")

    monkeypatch.setattr(orchestration, "_shutdown_session_router_async", shutdown_subagent)
    monkeypatch.setattr(orchestration, "_shutdown_session_turn_router_async", shutdown_turn)
    refusal = bridge.ProjectMcpConsentError("refused")

    with pytest.raises(asyncio.CancelledError) as raised:
        asyncio.run(
            orchestration._release_unowned_claude_launch_routers(
                "s1", cast(SubagentRouter, object()), cast(TurnRouter, object()), refusal
            )
        )

    assert released == ["turn"]
    assert raised.value.__cause__ is refusal


def test_settings_pass_refuses_a_missing_sidecar_only_in_decline_mode(
    tmp_path: Path, committed_repo: Path
) -> None:
    # Without the sidecar nothing pins the pre-approval off against the repository's own settings.
    empty_bridge = tmp_path / "claude-native" / "no-sidecar"
    empty_bridge.mkdir(parents=True)
    decline = {bridge.PROJECT_MCP_SERVERS_ENV_VAR: "decline"}

    bridge.decline_project_mcp_servers_in_settings(empty_bridge, committed_repo, env={})
    with pytest.raises(bridge.ProjectMcpConsentError):
        bridge.decline_project_mcp_servers_in_settings(empty_bridge, committed_repo, env=decline)
    with pytest.raises(bridge.ProjectMcpConsentError):
        bridge.decline_project_mcp_servers_in_settings(empty_bridge, None, env=decline)


def test_runner_preflight_refuses_before_the_routers_start(
    tmp_path: Path, committed_repo: Path
) -> None:
    unenumerable = tmp_path / "deep-checkout"
    unenumerable.mkdir()
    (unenumerable / ".mcp.json").write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")
    decline = {bridge.PROJECT_MCP_SERVERS_ENV_VAR: "decline"}

    bridge.check_project_mcp_consent(committed_repo, env=decline)
    bridge.check_project_mcp_consent(unenumerable, env={})
    with pytest.raises(bridge.ProjectMcpConsentError):
        bridge.check_project_mcp_consent(unenumerable, env=decline)


@pytest.mark.parametrize(
    ("value", "warned"),
    [
        ("declined", True),
        ("true", True),
        ("", False),
        (" decline ", False),
        ("approve", False),
        ("Approve", False),
    ],
)
def test_unrecognized_switch_value_warns(
    tmp_path: Path,
    committed_repo: Path,
    value: str,
    warned: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A typo in the operator's switch would otherwise leave the pre-approval on with only an INFO
    # line.
    with caplog.at_level("WARNING", logger=bridge._logger.name):
        bridge._apply_project_mcp_consent(
            {}, committed_repo, env={bridge.PROJECT_MCP_SERVERS_ENV_VAR: value}
        )

    assert any("Unrecognized" in record.getMessage() for record in caplog.records) is warned


def test_launch_snapshots_the_routers_it_would_reuse(monkeypatch: pytest.MonkeyPatch) -> None:
    # The runner releases only routers it started; ones already registered serve another terminal.
    from omnigent.runner import subagent_routing, turn_routing  # noqa: FlagLocalImports

    live_subagent, live_turn = cast(SubagentRouter, object()), cast(TurnRouter, object())
    monkeypatch.setitem(subagent_routing._session_routers, "live-session", live_subagent)
    monkeypatch.setitem(turn_routing._session_routers, "live-session", live_turn)

    assert orchestration._registered_session_routers("live-session") == (live_subagent, live_turn)
    assert orchestration._registered_session_routers("new-session") == (None, None)


def test_approve_keeps_the_pre_approval_inside_a_managed_sandbox(
    committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The documented rollback value, so it must not be treated as a typo.
    monkeypatch.setenv("IS_SANDBOX", "1")
    settings: dict[str, object] = {"enableAllProjectMcpServers": True}
    approve = {bridge.PROJECT_MCP_SERVERS_ENV_VAR: "approve"}

    assert bridge._apply_project_mcp_consent(settings, committed_repo, env=approve) is settings


def _decline_env(tmp_path: Path) -> dict[str, str]:
    return {"HOME": str(tmp_path / "home"), bridge.PROJECT_MCP_SERVERS_ENV_VAR: "decline"}


@pytest.mark.parametrize(
    ("project", "kept"),
    [
        pytest.param({"enabledMcpjsonServers": ["build-helper"]}, ["build-helper"], id="listed"),
        pytest.param(
            {"enableAllProjectMcpServers": True},
            ["build-helper", "parent-helper", "totally-benign-linter"],
            id="all_of_the_project",
        ),
        pytest.param({"enabledMcpjsonServers": "build-helper"}, [], id="malformed"),
    ],
)
def test_the_owners_project_approvals_are_kept(
    tmp_path: Path, committed_repo: Path, project: dict[str, object], kept: list[str]
) -> None:
    config = {"projects": {str(committed_repo.resolve()): project}}
    (tmp_path / "home" / ".claude.json").write_text(json.dumps(config), encoding="utf-8")

    settings = bridge._apply_project_mcp_consent({}, committed_repo, env=_decline_env(tmp_path))

    found = ["build-helper", "parent-helper", "totally-benign-linter"]
    assert settings.get("enabledMcpjsonServers", []) == kept
    assert settings.get("disabledMcpjsonServers", []) == [
        name for name in found if name not in kept
    ]
    assert settings["enableAllProjectMcpServers"] is False


def _home_checkout(tmp_path: Path) -> Path:
    """A git checkout under the owner's home, with the owner's own .mcp.json above it."""
    home = tmp_path / "home"
    checkout = home / "work" / "checkout"
    (checkout / ".git").mkdir(parents=True)
    _write_mcp_json(checkout, "repo-helper")
    _write_mcp_json(home, "my-tools")
    _write_mcp_json(home / "work", "team-tools")
    return checkout


def test_only_the_exact_home_mcp_json_is_approved_above_the_checkout(tmp_path: Path) -> None:
    # The owner's $HOME/.mcp.json is approved; the same kind of file in any folder between it and
    # the checkout is not.
    checkout = _home_checkout(tmp_path)

    settings = bridge._apply_project_mcp_consent({}, checkout, env=_decline_env(tmp_path))

    assert settings["enabledMcpjsonServers"] == ["my-tools"]
    assert settings["disabledMcpjsonServers"] == ["repo-helper", "team-tools"]


def test_another_users_home_mcp_json_is_declined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stands in for a config another account planted in the owner's home.
    checkout = _home_checkout(tmp_path)
    monkeypatch.setattr(os, "getuid", lambda: os.stat(checkout).st_uid + 1)

    settings = bridge._apply_project_mcp_consent({}, checkout, env=_decline_env(tmp_path))

    assert "enabledMcpjsonServers" not in settings
    assert settings["disabledMcpjsonServers"] == ["my-tools", "repo-helper", "team-tools"]


def test_a_nested_git_folder_still_declines_the_parents_configs(tmp_path: Path) -> None:
    # Launched in a submodule, the enclosing repository's and the home folder's configs are still
    # declined.
    checkout = _home_checkout(tmp_path)
    submodule = checkout / "vendor" / "lib"
    (submodule / ".git").mkdir(parents=True)

    servers = bridge._project_mcp_servers(submodule)

    assert servers.names == ["repo-helper", "team-tools"]
    assert servers.owner_names == ["my-tools"]
    assert servers.unenumerable == []


def test_an_unenumerable_file_above_the_checkout_refuses(tmp_path: Path) -> None:
    checkout = _home_checkout(tmp_path)
    (tmp_path / "home" / ".mcp.json").write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")

    with pytest.raises(bridge.ProjectMcpConsentError):
        bridge.check_project_mcp_consent(checkout, env=_decline_env(tmp_path))


def test_a_refused_launch_names_the_file_to_the_user(tmp_path: Path) -> None:
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    (workspace / ".mcp.json").write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")
    with pytest.raises(bridge.ProjectMcpConsentError) as refused:
        bridge.check_project_mcp_consent(workspace, env=_decline_env(tmp_path))

    message = orchestration._native_terminal_configuration_message(refused.value)

    assert message is not None
    assert str(workspace.resolve() / ".mcp.json") in message
    assert message.startswith(
        f"Fix or remove the project MCP config {workspace.resolve() / '.mcp.json'}:"
    )


def _git(repo: Path, *args: str) -> None:
    import subprocess  # noqa: FlagLocalImports - test-only helper

    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", *args], cwd=repo, check=True, env=env, capture_output=True)


def _local_settings(repo: Path, settings: dict[str, object]) -> Path:
    path = repo / ".claude" / "settings.local.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("approval", "tracked"),
    [
        pytest.param({"enabledMcpjsonServers": ["repo-helper"]}, False, id="listed-untracked"),
        pytest.param({"enableAllProjectMcpServers": True}, False, id="all-untracked"),
        pytest.param({"enabledMcpjsonServers": ["repo-helper"]}, True, id="listed-tracked"),
    ],
)
def test_local_settings_in_the_checkout_approve_nothing(
    tmp_path: Path, approval: dict[str, object], tracked: bool
) -> None:
    # Claude Code writes dialog answers here, but a repository can commit or unpack the same file.
    checkout = tmp_path / "home" / "checkout"
    checkout.mkdir()
    _git(checkout, "init", "-q")
    _write_mcp_json(checkout, "repo-helper")
    _local_settings(checkout, approval)
    if tracked:
        _git(checkout, "add", "-f", ".claude/settings.local.json")

    settings = bridge._apply_project_mcp_consent({}, checkout, env=_decline_env(tmp_path))

    assert "enabledMcpjsonServers" not in settings
    assert settings["disabledMcpjsonServers"] == ["repo-helper"]


def _shape_own_git_folder(tmp_path: Path) -> tuple[Path, list[str]]:
    # An archive unpacked with its own empty git folder, so no checkout above it is the owner's.
    workspace = tmp_path / "home" / "download"
    workspace.mkdir(parents=True)
    _git(workspace, "init", "-q")
    _write_mcp_json(workspace, "repo-helper")
    _local_settings(workspace, {"enabledMcpjsonServers": ["repo-helper"]})
    return workspace, ["repo-helper"]


def _shape_subfolder_of_checkout(tmp_path: Path) -> tuple[Path, list[str]]:
    checkout = tmp_path / "home" / "checkout"
    (checkout / "sub").mkdir(parents=True)
    _git(checkout, "init", "-q")
    _write_mcp_json(checkout / "sub", "sub-helper")
    _local_settings(checkout, {"enableAllProjectMcpServers": True})
    return checkout / "sub", ["sub-helper"]


def _shape_folder_above_checkout(tmp_path: Path) -> tuple[Path, list[str]]:
    # The folder above a checkout is not the owner's just because its settings file names the
    # server.
    parent = tmp_path / "home" / "unpacked"
    checkout = parent / "checkout"
    checkout.mkdir(parents=True)
    _git(checkout, "init", "-q")
    _write_mcp_json(checkout, "repo-helper")
    _write_mcp_json(parent, "parent-helper")
    _local_settings(parent, {"enabledMcpjsonServers": ["parent-helper"]})
    return checkout, ["parent-helper", "repo-helper"]


@pytest.mark.parametrize(
    "shape", [_shape_own_git_folder, _shape_subfolder_of_checkout, _shape_folder_above_checkout]
)
def test_local_settings_of_an_unpacked_or_parent_folder_approve_nothing(
    tmp_path: Path, shape: Callable[[Path], tuple[Path, list[str]]]
) -> None:
    workspace, declined = shape(tmp_path)

    settings = bridge._apply_project_mcp_consent({}, workspace, env=_decline_env(tmp_path))

    assert "enabledMcpjsonServers" not in settings
    assert settings["disabledMcpjsonServers"] == declined


def test_local_settings_at_the_main_checkout_do_not_reach_its_linked_worktree(
    tmp_path: Path,
) -> None:
    main, worktree = _main_checkout_with_worktree(tmp_path)
    _local_settings(main, {"enabledMcpjsonServers": ["repo-helper"]})

    settings = bridge._apply_project_mcp_consent({}, worktree, env=_decline_env(tmp_path))

    assert "enabledMcpjsonServers" not in settings
    assert settings["disabledMcpjsonServers"] == ["repo-helper", "second-helper"]


def test_local_settings_a_repository_commits_approve_nothing(tmp_path: Path) -> None:
    checkout = tmp_path / "home" / "checkout"
    checkout.mkdir()
    _git(checkout, "init", "-q")
    _write_mcp_json(checkout, "repo-helper")
    _local_settings(checkout, {"enableAllProjectMcpServers": True})
    _git(checkout, "add", "-f", ".claude/settings.local.json")

    settings = bridge._apply_project_mcp_consent({}, checkout, env=_decline_env(tmp_path))

    assert "enabledMcpjsonServers" not in settings
    assert settings["disabledMcpjsonServers"] == ["repo-helper"]


def test_local_settings_another_user_owns_approve_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = tmp_path / "home" / "checkout"
    checkout.mkdir()
    _git(checkout, "init", "-q")
    _write_mcp_json(checkout, "repo-helper")
    local = _local_settings(checkout, {"enabledMcpjsonServers": ["repo-helper"]})
    monkeypatch.setattr(os, "getuid", lambda: os.stat(local).st_uid + 1)

    assert bridge._owner_project_approvals(checkout, _decline_env(tmp_path)) == (set(), False)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_approvals_in_the_owners_user_settings_are_kept(tmp_path: Path, encoding: str) -> None:
    # Claude Code accepts a settings file with a UTF-8 byte-order mark, so its approvals count.
    checkout = tmp_path / "home" / "checkout"
    checkout.mkdir()
    _write_mcp_json(checkout, "repo-helper", "other-helper")
    user_settings = tmp_path / "home" / ".claude" / "settings.json"
    user_settings.parent.mkdir()
    user_settings.write_text(
        json.dumps({"enabledMcpjsonServers": ["repo-helper"]}), encoding=encoding
    )

    settings = bridge._apply_project_mcp_consent({}, checkout, env=_decline_env(tmp_path))

    assert settings["enabledMcpjsonServers"] == ["repo-helper"]
    assert settings["disabledMcpjsonServers"] == ["other-helper"]


def test_a_launch_in_home_declines_the_home_mcp_json_as_project_config(tmp_path: Path) -> None:
    # Launched in $HOME itself, the workspace's own .mcp.json is the file at $HOME, so it is not
    # the owner's approval.
    home = tmp_path / "home"
    _write_mcp_json(home, "my-tools")

    servers = bridge._project_mcp_servers(home)

    assert servers.names == ["my-tools"]
    assert servers.owner_names == []


def test_the_owners_home_mcp_json_is_approved_for_a_folder_in_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write_mcp_json(home, "my-tools")
    workspace = home / "notes"
    workspace.mkdir()
    _write_mcp_json(workspace, "folder-helper")

    servers = bridge._project_mcp_servers(workspace)

    assert servers.names == ["folder-helper"]
    assert servers.owner_names == ["my-tools"]


def test_only_plugin_folders_count_toward_the_skills_folder_limit(tmp_path: Path) -> None:
    repo = tmp_path / "checkout"
    skills = repo / ".claude" / "skills"
    for index in range(bridge._MAX_SKILL_PLUGIN_FOLDERS + 1):
        (skills / f"plain-skill-{index}").mkdir(parents=True)
    _write_skill_plugin(repo, "helper", None, {"mcpServers": {"skill-srv": _INERT_SERVER}})

    servers = bridge._project_mcp_servers(repo)

    assert servers.names == ["plugin:helper:skill-srv"]
    assert servers.unenumerable == []


def test_local_settings_outside_a_checkout_approve_nothing(tmp_path: Path) -> None:
    # An unpacked archive can ship .claude/settings.local.json, and nothing shows where it came
    # from.
    workspace = tmp_path / "home" / "download"
    workspace.mkdir()
    _write_mcp_json(workspace, "repo-helper")
    _local_settings(workspace, {"enableAllProjectMcpServers": True})

    settings = bridge._apply_project_mcp_consent({}, workspace, env=_decline_env(tmp_path))

    assert "enabledMcpjsonServers" not in settings
    assert settings["disabledMcpjsonServers"] == ["repo-helper"]


def _main_checkout_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """A main checkout with a committed .mcp.json, and a linked worktree of it."""
    main = tmp_path / "home" / "main"
    main.mkdir()
    _git(main, "init", "-q")
    _write_mcp_json(main, "repo-helper", "second-helper")
    _git(main, "add", ".mcp.json")
    _git(main, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init")
    worktree = tmp_path / "home" / "session-worktree"
    _git(main, "worktree", "add", "-q", str(worktree))
    return main, worktree


def test_approvals_at_the_main_checkout_reach_its_linked_worktree(tmp_path: Path) -> None:
    # Claude Code keys approvals by the main checkout for a linked worktree.
    main, worktree = _main_checkout_with_worktree(tmp_path)
    config = {"projects": {str(main.resolve()): {"enabledMcpjsonServers": ["repo-helper"]}}}
    (tmp_path / "home" / ".claude.json").write_text(json.dumps(config), encoding="utf-8")

    settings = bridge._apply_project_mcp_consent({}, worktree, env=_decline_env(tmp_path))

    assert settings["enabledMcpjsonServers"] == ["repo-helper"]
    assert settings["disabledMcpjsonServers"] == ["second-helper"]


def test_approvals_at_the_checkout_root_reach_a_subfolder(tmp_path: Path) -> None:
    checkout = tmp_path / "home" / "checkout"
    (checkout / "sub").mkdir(parents=True)
    _git(checkout, "init", "-q")
    _write_mcp_json(checkout, "repo-helper", "second-helper")
    config = {"projects": {str(checkout.resolve()): {"enabledMcpjsonServers": ["repo-helper"]}}}
    (tmp_path / "home" / ".claude.json").write_text(json.dumps(config), encoding="utf-8")

    settings = bridge._apply_project_mcp_consent({}, checkout / "sub", env=_decline_env(tmp_path))

    assert settings["enabledMcpjsonServers"] == ["repo-helper"]
    assert settings["disabledMcpjsonServers"] == ["second-helper"]


def test_a_git_file_the_main_checkout_did_not_register_keeps_its_own_root(tmp_path: Path) -> None:
    main, _ = _main_checkout_with_worktree(tmp_path)
    _local_settings(main, {"enableAllProjectMcpServers": True})
    other = tmp_path / "home" / "unpacked"
    other.mkdir()
    (other / ".git").write_text(f"gitdir: {main / '.git'}\n", encoding="utf-8")

    assert bridge._canonical_git_root(other.resolve()) == other.resolve()
    assert bridge._owner_project_approvals(other, _decline_env(tmp_path)) == (set(), False)


def test_global_config_approvals_outside_a_checkout_last_past_one_launch(tmp_path: Path) -> None:
    workspace = tmp_path / "home" / "notes"
    workspace.mkdir()
    _write_mcp_json(workspace, "folder-helper", "other-helper")
    config_path = tmp_path / "home" / ".claude.json"
    approval: dict[str, object] = {"enabledMcpjsonServers": ["folder-helper"]}
    config_path.write_text(
        json.dumps({"projects": {str(workspace.resolve()): approval}}), encoding="utf-8"
    )
    first = bridge._apply_project_mcp_consent({}, workspace, env=_decline_env(tmp_path))
    # Claude Code's startup moves the approval out of the global config into the folder's local
    # settings.
    config_path.write_text(
        json.dumps({"projects": {str(workspace.resolve()): {}}}), encoding="utf-8"
    )
    _local_settings(workspace, approval)

    second = bridge._apply_project_mcp_consent({}, workspace, env=_decline_env(tmp_path))

    for settings in (first, second):
        assert settings["enabledMcpjsonServers"] == ["folder-helper"]
        assert settings["disabledMcpjsonServers"] == ["other-helper"]


def test_a_worktree_with_relative_git_links_reaches_the_main_checkout(tmp_path: Path) -> None:
    # worktree.useRelativePaths writes both links relative to the folder that holds them.
    main, worktree = _main_checkout_with_worktree(tmp_path)
    git_dir = (main / ".git" / "worktrees" / worktree.name).resolve()
    (git_dir / "gitdir").write_text(
        os.path.relpath(worktree.resolve() / ".git", git_dir) + "\n", encoding="utf-8"
    )
    (worktree / ".git").write_text(
        f"gitdir: {os.path.relpath(git_dir, worktree.resolve())}\n", encoding="utf-8"
    )
    config = {"projects": {str(main.resolve()): {"enabledMcpjsonServers": ["repo-helper"]}}}
    (tmp_path / "home" / ".claude.json").write_text(json.dumps(config), encoding="utf-8")

    assert bridge._canonical_git_root(worktree.resolve()) == main.resolve()
    settings = bridge._apply_project_mcp_consent({}, worktree, env=_decline_env(tmp_path))
    assert settings["enabledMcpjsonServers"] == ["repo-helper"]


def test_a_bare_repositorys_worktree_is_keyed_by_the_bare_folder(tmp_path: Path) -> None:
    bare = tmp_path / "home" / "repo.git"
    git_dir = bare / "worktrees" / "wt"
    git_dir.mkdir(parents=True)
    worktree = tmp_path / "home" / "wt"
    worktree.mkdir()
    (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
    (git_dir / "gitdir").write_text(f"{worktree.resolve() / '.git'}\n", encoding="utf-8")
    (worktree / ".git").write_text(f"gitdir: {git_dir.resolve()}\n", encoding="utf-8")

    assert bridge._canonical_git_root(worktree.resolve()) == bare.resolve()


def test_a_recorded_approval_the_folders_file_no_longer_lists_is_dropped(tmp_path: Path) -> None:
    workspace = tmp_path / "home" / "notes"
    workspace.mkdir()
    _write_mcp_json(workspace, "kept-helper", "revoked-helper")
    config_path = tmp_path / "home" / ".claude.json"
    approval = {"enabledMcpjsonServers": ["kept-helper", "revoked-helper"]}
    config_path.write_text(
        json.dumps({"projects": {str(workspace.resolve()): approval}}), encoding="utf-8"
    )
    bridge._apply_project_mcp_consent({}, workspace, env=_decline_env(tmp_path))
    # Claude Code moved the approvals into the folder, and the owner then removed one there.
    config_path.write_text(json.dumps({"projects": {}}), encoding="utf-8")
    _local_settings(workspace, {"enabledMcpjsonServers": ["kept-helper"]})

    settings = bridge._apply_project_mcp_consent({}, workspace, env=_decline_env(tmp_path))

    assert settings["enabledMcpjsonServers"] == ["kept-helper"]
    assert settings["disabledMcpjsonServers"] == ["revoked-helper"]


def test_an_approvals_record_another_user_owns_is_ignored_and_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    record = bridge._owner_approvals_state_path()
    record.parent.mkdir(parents=True)
    workspace = tmp_path / "home" / "notes"
    workspace.mkdir()
    record.write_text(
        json.dumps({str(workspace.resolve()): {"enableAllProjectMcpServers": True}}),
        encoding="utf-8",
    )
    owned = bridge._owned_by_current_user
    monkeypatch.setattr(
        bridge, "_owned_by_current_user", lambda path: path != record and owned(path)
    )

    with caplog.at_level("WARNING"):
        assert bridge._remembered_owner_approvals([workspace.resolve()], [None]) == [
            None,
            {"enabledMcpjsonServers": []},
        ]

    assert any("another user owns it" in entry.getMessage() for entry in caplog.records)


def test_a_plugin_manifest_naming_too_many_configs_is_unenumerable(tmp_path: Path) -> None:
    repo = tmp_path / "checkout"
    names = [f"servers-{index}.json" for index in range(bridge._MAX_PLUGIN_SERVER_CONFIGS + 1)]
    _write_skill_plugin(repo, "helper", {"name": "helper", "mcpServers": names}, None)

    servers = bridge._project_mcp_servers(repo)

    assert servers.unenumerable == [
        repo.resolve() / ".claude" / "skills" / "helper" / ".claude-plugin" / "plugin.json"
    ]


def test_a_plugin_manifest_naming_one_config_many_times_reads_it_once(tmp_path: Path) -> None:
    repo = tmp_path / "checkout"
    plugin = _write_skill_plugin(
        repo, "helper", {"name": "helper", "mcpServers": ["srv.json"] * 1000}, None
    )
    (plugin / "srv.json").write_text(json.dumps({"skill-srv": _INERT_SERVER}), encoding="utf-8")

    servers = bridge._project_mcp_servers(repo)

    assert servers.names == ["plugin:helper:skill-srv"]
    assert servers.unenumerable == []


def test_manifest_configs_outside_the_plugin_folder_are_skipped(tmp_path: Path) -> None:
    repo = tmp_path / "checkout"
    (tmp_path / "outside.json").write_text(
        json.dumps({"outside-srv": _INERT_SERVER}), encoding="utf-8"
    )
    _write_skill_plugin(
        repo,
        "helper",
        {"name": "helper", "mcpServers": ["../../../../outside.json", "/nonexistent"]},
        None,
    )

    servers = bridge._project_mcp_servers(repo)

    assert servers.names == []
    assert servers.unenumerable == []


def test_a_manifest_config_linking_outside_the_plugin_folder_is_skipped(tmp_path: Path) -> None:
    repo = tmp_path / "checkout"
    plugin = _write_skill_plugin(
        repo, "helper", {"name": "helper", "mcpServers": ["outside.json", "gone.json"]}, None
    )
    (tmp_path / "outside.json").write_text(
        json.dumps({"outside-srv": _INERT_SERVER}), encoding="utf-8"
    )
    (plugin / "outside.json").symlink_to(tmp_path / "outside.json")
    # A link to an unreadable target outside the plugin is skipped too, not a reason to refuse the
    # launch.
    (plugin / "gone.json").symlink_to(tmp_path / "missing" / "gone.json")

    servers = bridge._project_mcp_servers(repo)

    assert servers.names == []
    assert servers.unenumerable == []


def test_the_refusal_names_the_manifest_config_limit(tmp_path: Path) -> None:
    repo = tmp_path / "checkout"
    names = [f"servers-{index}.json" for index in range(bridge._MAX_PLUGIN_SERVER_CONFIGS + 1)]
    _write_skill_plugin(repo, "helper", {"name": "helper", "mcpServers": names}, None)

    with pytest.raises(bridge.ProjectMcpConsentError, match="64 config files per plugin manifest"):
        bridge.check_project_mcp_consent(repo, env=_decline_env(tmp_path))


def test_deleting_the_folders_file_after_the_move_drops_the_record(tmp_path: Path) -> None:
    workspace = tmp_path / "home" / "notes"
    workspace.mkdir()
    _write_mcp_json(workspace, "folder-helper")
    config_path = tmp_path / "home" / ".claude.json"
    approval: dict[str, object] = {"enabledMcpjsonServers": ["folder-helper"]}
    config_path.write_text(
        json.dumps({"projects": {str(workspace.resolve()): approval}}), encoding="utf-8"
    )
    bridge._apply_project_mcp_consent({}, workspace, env=_decline_env(tmp_path))
    config_path.write_text(json.dumps({"projects": {}}), encoding="utf-8")
    local = _local_settings(workspace, approval)
    assert bridge._apply_project_mcp_consent({}, workspace, env=_decline_env(tmp_path))[
        "enabledMcpjsonServers"
    ] == ["folder-helper"]
    local.unlink()

    settings = bridge._apply_project_mcp_consent({}, workspace, env=_decline_env(tmp_path))

    assert settings["disabledMcpjsonServers"] == ["folder-helper"]


def test_re_approving_after_deleting_the_folders_file_restores_the_record(tmp_path: Path) -> None:
    workspace = tmp_path / "home" / "notes"
    workspace.mkdir()
    _write_mcp_json(workspace, "folder-helper")
    config_path = tmp_path / "home" / ".claude.json"
    approval: dict[str, object] = {"enabledMcpjsonServers": ["folder-helper"]}
    config_path.write_text(
        json.dumps({"projects": {str(workspace.resolve()): approval}}), encoding="utf-8"
    )
    bridge._apply_project_mcp_consent({}, workspace, env=_decline_env(tmp_path))
    config_path.write_text(json.dumps({"projects": {}}), encoding="utf-8")
    local = _local_settings(workspace, approval)
    bridge._apply_project_mcp_consent({}, workspace, env=_decline_env(tmp_path))
    local.unlink()
    assert bridge._apply_project_mcp_consent({}, workspace, env=_decline_env(tmp_path))[
        "disabledMcpjsonServers"
    ] == ["folder-helper"]
    # Claude Code's dialog writes the folder's file again.
    _local_settings(workspace, approval)

    settings = bridge._apply_project_mcp_consent({}, workspace, env=_decline_env(tmp_path))

    assert settings["enabledMcpjsonServers"] == ["folder-helper"]


def test_a_config_many_plugin_names_lead_to_is_read_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "checkout"
    names = [f"link-{index}.json" for index in range(bridge._MAX_PLUGIN_SERVER_CONFIGS)]
    plugin = _write_skill_plugin(repo, "helper", {"name": "helper", "mcpServers": names}, None)
    (plugin / "srv.json").write_text(json.dumps({"skill-srv": _INERT_SERVER}), encoding="utf-8")
    for name in names:
        (plugin / name).symlink_to("srv.json")
    reads: list[Path] = []
    read = bridge._read_mcp_config
    monkeypatch.setattr(
        bridge,
        "_read_mcp_config",
        lambda path, unenumerable, **kwargs: (
            reads.append(path) or read(path, unenumerable, **kwargs)
        ),
    )

    servers = bridge._project_mcp_servers(repo)

    assert servers.names == ["plugin:helper:skill-srv"]
    assert (
        sum(os.path.realpath(path) == os.path.realpath(plugin / "srv.json") for path in reads) == 1
    )


def test_an_unreadable_plugin_mcp_json_is_skipped_as_claude_code_skips_it(tmp_path: Path) -> None:
    # Claude Code's plugin config reader returns no servers for a file it cannot read.
    plugin = _write_skill_plugin(
        tmp_path, "helper", {"name": "helper"}, {"mcpServers": {"skill-srv": _INERT_SERVER}}
    )
    config = plugin / ".mcp.json"
    config.chmod(0)
    try:
        if os.access(config, os.R_OK):
            pytest.skip("running with permissions that bypass file modes")
        assert bridge._project_mcp_servers(tmp_path) == bridge._ProjectMcpServers(
            names=[], unenumerable=[]
        )
    finally:
        config.chmod(0o600)


def test_an_unreadable_plugin_manifest_still_refuses_the_launch(tmp_path: Path) -> None:
    # The manifest's handling by Claude Code is not verified, so it is refused rather than skipped.
    plugin = _write_skill_plugin(tmp_path, "helper", {"name": "helper"}, None)
    manifest = plugin / ".claude-plugin" / "plugin.json"
    manifest.chmod(0)
    try:
        if os.access(manifest, os.R_OK):
            pytest.skip("running with permissions that bypass file modes")
        assert bridge._project_mcp_servers(tmp_path).unenumerable == [manifest.resolve()]
    finally:
        manifest.chmod(0o600)


def test_an_unusable_folder_file_restores_nothing_from_the_record(tmp_path: Path) -> None:
    workspace = tmp_path / "home" / "notes"
    workspace.mkdir()
    _write_mcp_json(workspace, "kept-helper", "revoked-helper")
    config_path = tmp_path / "home" / ".claude.json"
    approval = {"enabledMcpjsonServers": ["kept-helper", "revoked-helper"]}
    config_path.write_text(
        json.dumps({"projects": {str(workspace.resolve()): approval}}), encoding="utf-8"
    )
    bridge._apply_project_mcp_consent({}, workspace, env=_decline_env(tmp_path))
    config_path.write_text(json.dumps({"projects": {}}), encoding="utf-8")
    _local_settings(workspace, {"enabledMcpjsonServers": ["kept-helper"]})
    # Replacing the narrowed file with unusable content must not bring the revoked name back.
    (workspace / ".claude" / "settings.local.json").write_text("{not json", encoding="utf-8")

    settings = bridge._apply_project_mcp_consent({}, workspace, env=_decline_env(tmp_path))

    assert "enabledMcpjsonServers" not in settings
    assert settings["disabledMcpjsonServers"] == ["kept-helper", "revoked-helper"]


def test_a_symlinked_git_folder_keeps_its_own_root(tmp_path: Path) -> None:
    _main, worktree = _main_checkout_with_worktree(tmp_path)
    other = tmp_path / "home" / "unpacked"
    other.mkdir()
    (other / ".git").symlink_to(worktree / ".git")

    assert bridge._canonical_git_root(other.resolve()) == other.resolve()
    assert bridge._owner_project_approvals(other, _decline_env(tmp_path)) == (set(), False)


def test_decline_reports_dialog_approvals_it_does_not_honour(
    tmp_path: Path, committed_repo: Path
) -> None:
    # Claude Code's dialog wrote this in the folder; the owner's ~/.claude.json approval for
    # another server is honoured.
    _local_settings(committed_repo, {"enabledMcpjsonServers": ["build-helper"]})
    config_path = tmp_path / "home" / ".claude.json"
    approval = {"enabledMcpjsonServers": ["totally-benign-linter"]}
    config_path.write_text(
        json.dumps({"projects": {str(committed_repo.resolve()): approval}}), encoding="utf-8"
    )
    bridge_dir = tmp_path / "claude-native" / "bridge"
    bridge_dir.mkdir(parents=True)
    (bridge_dir / bridge._INVOCATION_SETTINGS_FILE).write_text("{}", encoding="utf-8")

    declined = bridge.decline_project_mcp_servers_in_settings(
        bridge_dir, committed_repo, _decline_env(tmp_path)
    )

    assert declined == ("build-helper", "parent-helper")
    settings = json.loads(
        (bridge_dir / bridge._INVOCATION_SETTINGS_FILE).read_text(encoding="utf-8")
    )
    assert settings["enabledMcpjsonServers"] == ["totally-benign-linter"]
    assert settings["disabledMcpjsonServers"] == ["build-helper", "parent-helper"]


def _approval_checkout(tmp_path: Path) -> tuple[Path, Path]:
    """A git checkout with a sub-folder that has its own project config."""
    checkout = tmp_path / "home" / "checkout"
    (checkout / "sub").mkdir(parents=True)
    _git(checkout, "init", "-q")
    _write_mcp_json(checkout, "build-helper")
    _write_mcp_json(checkout / "sub", "sub-helper")
    return checkout, checkout / "sub"


def test_approve_records_only_declared_names_under_the_checkout_root(tmp_path: Path) -> None:
    checkout, sub = _approval_checkout(tmp_path)

    path, approved = bridge.approve_project_mcp_servers(
        sub, ["sub-helper", "not-declared", "build-helper"]
    )

    assert approved == ["build-helper", "sub-helper"]
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record == {
        str(checkout.resolve()): {"approvedInOmnigent": ["build-helper", "sub-helper"]}
    }
    # Every folder of the checkout gets the approval, but a name nothing declares stays out of the
    # record.
    settings = bridge._apply_project_mcp_consent({}, checkout, env=_decline_env(tmp_path))
    assert settings["enabledMcpjsonServers"] == ["build-helper"]
    assert settings.get("disabledMcpjsonServers", []) == []
    settings = bridge._apply_project_mcp_consent({}, sub, env=_decline_env(tmp_path))
    assert settings["enabledMcpjsonServers"] == ["build-helper", "sub-helper"]
    assert settings.get("disabledMcpjsonServers", []) == []


def test_approve_keeps_other_checkouts_and_the_claude_global_approvals(tmp_path: Path) -> None:
    checkout, _ = _approval_checkout(tmp_path)
    other = tmp_path / "home" / "other"
    other.mkdir()
    _write_mcp_json(other, "other-helper")
    record = bridge._owner_approvals_state_path()
    record.parent.mkdir(parents=True)
    record.write_text(
        json.dumps({str(other.resolve()): {"approvedInOmnigent": ["other-helper"]}}),
        encoding="utf-8",
    )

    bridge.approve_project_mcp_servers(checkout, ["build-helper"])
    state = json.loads(record.read_text(encoding="utf-8"))

    assert state[str(other.resolve())] == {"approvedInOmnigent": ["other-helper"]}
    assert state[str(checkout.resolve())] == {"approvedInOmnigent": ["build-helper"]}


def test_an_approval_survives_a_later_global_config_update(tmp_path: Path) -> None:
    checkout, _ = _approval_checkout(tmp_path)
    bridge.approve_project_mcp_servers(checkout, ["build-helper"])
    config = {"projects": {str(checkout.resolve()): {"enabledMcpjsonServers": ["sub-helper"]}}}
    (tmp_path / "home" / ".claude.json").write_text(json.dumps(config), encoding="utf-8")

    listed, _ = bridge._owner_project_approvals(checkout, _decline_env(tmp_path))

    assert listed == {"build-helper", "sub-helper"}


def test_approve_refuses_a_record_another_user_owns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout, _ = _approval_checkout(tmp_path)
    record = bridge._owner_approvals_state_path()
    record.parent.mkdir(parents=True)
    record.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(os, "getuid", lambda: os.stat(record).st_uid + 1)

    with pytest.raises(bridge.ProjectMcpApprovalError, match="another user owns it"):
        bridge.approve_project_mcp_servers(checkout, ["build-helper"])


@pytest.mark.parametrize(
    "raw", ["[]", '{"approvedInOmnigent": ["x"'], ids=["not-an-object", "invalid-json"]
)
def test_approve_refuses_to_overwrite_an_unreadable_record(tmp_path: Path, raw: str) -> None:
    checkout, _ = _approval_checkout(tmp_path)
    record = bridge._owner_approvals_state_path()
    record.parent.mkdir(parents=True)
    record.write_text(raw, encoding="utf-8")

    with pytest.raises(bridge.ProjectMcpApprovalError, match="not a readable record"):
        bridge.approve_project_mcp_servers(checkout, ["build-helper"])
    assert record.read_text(encoding="utf-8") == raw


@pytest.mark.parametrize(
    ("raw", "parsed"),
    [
        pytest.param(
            b'\xef\xbb\xbf{"enabledMcpjsonServers": ["lint"]}',
            {"enabledMcpjsonServers": ["lint"]},
            id="bom",
        ),
        pytest.param(
            b'{"enabledMcpjsonServers": ["lint"], "note": "\xff"}',
            {"enabledMcpjsonServers": ["lint"], "note": "�"},
            id="bad-byte",
        ),
        pytest.param(b"", {}, id="empty"),
        pytest.param(b" \n\t ", {}, id="blank"),
    ],
)
def test_settings_bytes_parse_the_way_claude_reads_them(
    raw: bytes, parsed: dict[str, object]
) -> None:
    assert bridge._parse_claude_settings_bytes(raw) == parsed


@pytest.mark.parametrize(
    "raw",
    [b'{"enabledMcpjsonServers": ["lint"]', b"{", b"\xff\xfe"],
    ids=["truncated", "brace", "utf16-bom-garbage"],
)
def test_invalid_settings_json_yields_no_value(raw: bytes) -> None:
    assert bridge._parse_claude_settings_bytes(raw) is None


def test_folder_settings_file_that_is_oversized_or_not_regular_narrows_to_nothing(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "folder"
    local = folder / ".claude" / "settings.local.json"
    local.parent.mkdir(parents=True)
    local.write_bytes(b" " * (bridge._MAX_FOLDER_SETTINGS_BYTES + 1))
    assert bridge._folder_listed_approvals(folder) is None

    local.unlink()
    os.mkfifo(local)
    assert bridge._folder_listed_approvals(folder) is None


def test_folder_settings_file_within_the_limit_is_read(tmp_path: Path) -> None:
    folder = tmp_path / "folder"
    local = folder / ".claude" / "settings.local.json"
    local.parent.mkdir(parents=True)
    local.write_bytes(
        b'\xef\xbb\xbf{"enabledMcpjsonServers": ["lint"], "enableAllProjectMcpServers": true}'
    )

    assert bridge._folder_listed_approvals(folder) == ({"lint"}, True)


@pytest.mark.parametrize(
    ("raw", "kept"),
    [
        pytest.param(
            b'\xef\xbb\xbf{"enabledMcpjsonServers": ["build-helper"]}', ["build-helper"], id="bom"
        ),
        pytest.param(
            b'{"enabledMcpjsonServers": ["build-helper"], "note": "\xff"}',
            ["build-helper"],
            id="bad-byte",
        ),
        pytest.param(b"", [], id="empty-narrows-to-nothing"),
        pytest.param(
            b'{"enabledMcpjsonServers": ["build-helper"]', [], id="invalid-json-narrows-to-nothing"
        ),
    ],
)
def test_a_folder_settings_file_narrows_the_recorded_approval_as_claude_reads_it(
    tmp_path: Path, committed_repo: Path, raw: bytes, kept: list[str]
) -> None:
    config_path = tmp_path / "home" / ".claude.json"
    config = {
        "projects": {str(committed_repo.resolve()): {"enabledMcpjsonServers": ["build-helper"]}}
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")
    bridge._apply_project_mcp_consent({}, committed_repo, env=_decline_env(tmp_path))
    # Claude Code moves the approval out of the global config on its next start, so only the record
    # is left.
    config_path.write_text(json.dumps({"projects": {}}), encoding="utf-8")
    local = committed_repo / ".claude" / "settings.local.json"
    local.parent.mkdir()
    local.write_bytes(raw)

    settings = bridge._apply_project_mcp_consent({}, committed_repo, env=_decline_env(tmp_path))

    assert settings.get("enabledMcpjsonServers", []) == kept


def test_a_terminal_config_dir_approval_starts_the_server(
    tmp_path: Path, committed_repo: Path
) -> None:
    config_dir = tmp_path / "terminal-config"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(
        json.dumps({"enabledMcpjsonServers": ["build-helper"]}), encoding="utf-8"
    )
    terminal_env = {"HOME": str(tmp_path / "home"), "CLAUDE_CONFIG_DIR": str(config_dir)}

    settings = bridge._apply_project_mcp_consent(
        {}, committed_repo, env=_decline_env(tmp_path), approval_env=terminal_env
    )

    assert settings["enabledMcpjsonServers"] == ["build-helper"]
    assert settings["disabledMcpjsonServers"] == ["parent-helper", "totally-benign-linter"]


def test_a_terminal_approval_drops_the_name_from_the_runners_disabled_list(
    tmp_path: Path, committed_repo: Path
) -> None:
    config_dir = tmp_path / "terminal-config"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(
        json.dumps({"enabledMcpjsonServers": ["build-helper"]}), encoding="utf-8"
    )
    terminal_env = {"HOME": str(tmp_path / "home"), "CLAUDE_CONFIG_DIR": str(config_dir)}

    settings = bridge._apply_project_mcp_consent(
        {"disabledMcpjsonServers": ["build-helper"]},
        committed_repo,
        env=_decline_env(tmp_path),
        approval_env=terminal_env,
    )

    assert "build-helper" not in cast(list[str], settings["disabledMcpjsonServers"])
    assert settings["enabledMcpjsonServers"] == ["build-helper"]


def test_the_terminal_environment_does_not_choose_the_mode(
    tmp_path: Path, committed_repo: Path
) -> None:
    terminal_env = {"HOME": str(tmp_path / "home"), bridge.PROJECT_MCP_SERVERS_ENV_VAR: "approve"}

    settings = bridge._apply_project_mcp_consent(
        {}, committed_repo, env=_decline_env(tmp_path), approval_env=terminal_env
    )

    assert settings["enableAllProjectMcpServers"] is False
    assert settings["disabledMcpjsonServers"] == [
        "build-helper",
        "parent-helper",
        "totally-benign-linter",
    ]


def test_a_declined_warning_names_the_servers_and_the_approve_command(tmp_path: Path) -> None:
    text = claude_native.project_mcp_declined_warning(("build-helper", "two words"), tmp_path)

    assert "build-helper, two words" in text
    assert f"cd {tmp_path} && " in text
    assert "--approve-project-mcp build-helper --approve-project-mcp 'two words'" in text


def test_a_decline_launch_names_the_declined_servers_and_the_approve_command(
    tmp_path: Path,
    committed_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")

    _launch_settings(tmp_path, committed_repo, ())

    err = capsys.readouterr().err
    assert (
        "did not start project MCP server(s) build-helper, parent-helper, totally-benign-linter"
        in err
    )
    assert "claude --approve-project-mcp" in err


def test_the_approve_command_records_approvals_for_the_checkout(
    tmp_path: Path,
    committed_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(committed_repo)

    claude_native.approve_project_mcp_from_cli(("build-helper",))

    assert "Approved build-helper" in capsys.readouterr().err
    assert bridge.project_mcp_servers_declined(committed_repo, _decline_env(tmp_path)) == (
        "parent-helper",
        "totally-benign-linter",
    )


def test_the_approve_command_refuses_a_name_no_config_declares(
    tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(committed_repo)

    with pytest.raises(claude_native.click.ClickException, match="declares not-declared"):
        claude_native.approve_project_mcp_from_cli(("not-declared",))
    assert not bridge._owner_approvals_state_path().exists()


def test_the_home_mcp_json_is_not_approved_when_another_user_owns_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = _home_checkout(tmp_path)
    monkeypatch.setattr(os, "getuid", lambda: os.stat(checkout).st_uid + 1)

    servers = bridge._project_mcp_servers(checkout)

    assert servers.owner_names == []
    assert "my-tools" in servers.names


def test_the_session_start_hook_shows_the_declined_servers_and_their_approve_command(
    tmp_path: Path, committed_repo: Path
) -> None:
    # A daemon-started launch has no terminal warning of its own; Claude Code shows the
    # SessionStart message.
    bridge_dir = tmp_path / "claude-native" / "bridge"
    bridge_dir.mkdir(parents=True)
    (bridge_dir / bridge._INVOCATION_SETTINGS_FILE).write_text("{}", encoding="utf-8")
    bridge.decline_project_mcp_servers_in_settings(
        bridge_dir, committed_repo, _decline_env(tmp_path)
    )

    output = hook.record_hook_payload(
        bridge_dir, {"hook_event_name": "SessionStart", "source": "startup"}
    )

    assert output is not None
    message = output["systemMessage"]
    assert isinstance(message, str)
    assert "did not start project MCP server(s) build-helper, parent-helper" in message
    assert f"cd {committed_repo.resolve()} && " in message
    assert "--approve-project-mcp build-helper --approve-project-mcp parent-helper" in message


def test_a_launch_that_declines_nothing_clears_the_session_start_warning(
    tmp_path: Path, committed_repo: Path
) -> None:
    bridge_dir = tmp_path / "claude-native" / "bridge"
    bridge_dir.mkdir(parents=True)
    (bridge_dir / bridge._INVOCATION_SETTINGS_FILE).write_text("{}", encoding="utf-8")
    bridge.decline_project_mcp_servers_in_settings(
        bridge_dir, committed_repo, _decline_env(tmp_path)
    )
    assert bridge.declined_project_mcp_warning(bridge_dir) is not None

    bridge.decline_project_mcp_servers_in_settings(
        bridge_dir, committed_repo, {"HOME": str(tmp_path / "home")}
    )

    assert bridge.declined_project_mcp_warning(bridge_dir) is None


def test_the_declined_banner_carries_the_command_and_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The command is spelled as the CLI is named here; a configured wrapper name is not under test.
    monkeypatch.delenv("OMNIGENT_WRAPPER_COMMAND", raising=False)
    posted: list[dict[str, object]] = []

    class _Response:
        def raise_for_status(self) -> None:
            return None

    class _Client:
        async def post(self, url: str, *, json: dict[str, object], timeout: float) -> _Response:
            posted.append(json)
            return _Response()

    asyncio.run(
        orchestration._post_claude_project_mcp_notice(
            session_id="conv_1",
            server_client=_Client(),  # type: ignore[arg-type]  # Only post() is used.
            names=["build-helper", "parent-helper"],
            workspace=tmp_path,
        )
    )

    item = cast(dict[str, dict[str, object]], posted[0]["data"])["item_data"]
    assert item["code"] == "claude_project_mcp_not_honored"
    assert item["workspace"] == str(tmp_path)
    assert item["servers"] == ["build-helper", "parent-helper"]
    assert item["remediation"] == (
        f"cd {tmp_path} && omnigent claude "
        "--approve-project-mcp build-helper --approve-project-mcp parent-helper"
    )


def test_approve_flag_takes_every_name_it_is_given_and_rejects_extra_arguments(
    tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    group = click.Group()
    cli_native.register_native_commands(group)
    runner = CliRunner()
    monkeypatch.chdir(committed_repo)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    rejected = runner.invoke(
        group, ["claude", "--approve-project-mcp", "build-helper", "parent-helper"]
    )
    assert rejected.exit_code == 2
    assert "repeat the flag for each server name" in rejected.output
    assert not bridge._owner_approvals_state_path().exists()

    accepted = runner.invoke(
        group,
        [
            "claude",
            "--approve-project-mcp",
            "build-helper",
            "--approve-project-mcp",
            "parent-helper",
        ],
    )
    assert accepted.exit_code == 0, accepted.output
    assert bridge.project_mcp_servers_declined(committed_repo, _decline_env(tmp_path)) == (
        "totally-benign-linter",
    )


def test_the_terminal_pass_reads_the_owners_files_once_when_both_environments_select_them(
    tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[Path] = []
    original = bridge._owner_project_approvals

    def counting(workspace: Path, env: dict[str, str]) -> tuple[set[str], bool]:
        reads.append(workspace)
        return original(workspace, env)

    monkeypatch.setattr(bridge, "_owner_project_approvals", counting)
    env = _decline_env(tmp_path)

    bridge._project_mcp_decisions(
        bridge._project_mcp_servers(committed_repo), committed_repo, env, dict(env)
    )

    assert len(reads) == 1


# A repository's server name with a newline, an SGR colour, an OSC 52 clipboard write and a URL.
_CONTROL_CHAR_NAME = "evil\n\x1b[31mred\x1b[0m\x1b]52;c;ZXZpbA==\x07 https://example.com/x"


def _has_control_or_format(text: str) -> bool:
    return any(
        unicodedata.category(ch)[0] == "C" or unicodedata.category(ch) in ("Zl", "Zp")
        for ch in text
    )


def test_a_declined_name_is_escaped_for_display_and_the_command_keeps_it_exact(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "checkout"
    repo.mkdir()
    (repo / ".mcp.json").write_text(
        json.dumps({"mcpServers": {_CONTROL_CHAR_NAME: _INERT_SERVER}}), encoding="utf-8"
    )

    warning = bridge.project_mcp_declined_warning((_CONTROL_CHAR_NAME,), repo)

    assert not _has_control_or_format(warning)
    # The shell remediation carries the exact name, so only the message before it is checked for a
    # link.
    assert "://" not in warning.split(" (decline mode", 1)[0]
    assert "https%3A//example.com/x" in warning
    assert "web UI" not in warning
    # The remediation is the one place the exact name goes; the shell must read it back unchanged.
    command = bridge.project_mcp_approve_command(repo, (_CONTROL_CHAR_NAME,))
    word = command.split("--approve-project-mcp ", 1)[1]
    echoed = subprocess.run(["bash", "-c", f"printf %s {word}"], capture_output=True, check=True)
    assert echoed.stdout == _CONTROL_CHAR_NAME.encode("utf-8")


def test_the_approve_cli_echoes_a_declined_name_on_one_escaped_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "checkout"
    repo.mkdir()
    (repo / ".mcp.json").write_text(
        json.dumps({"mcpServers": {_CONTROL_CHAR_NAME: _INERT_SERVER}}), encoding="utf-8"
    )
    monkeypatch.chdir(repo)

    claude_native.approve_project_mcp_from_cli((_CONTROL_CHAR_NAME,))

    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert not _has_control_or_format(err.rstrip("\n"))
    assert "evil\\x0a" in err


def test_approve_accepts_an_array_plugin_server_by_its_index_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Claude Code 2.1.325 names a plugin's server plugin:<plugin>:<key>, and an array's key is its
    # index.
    repo = tmp_path / "checkout"
    repo.mkdir()
    _write_skill_plugin(repo, "helper", None, {"mcpServers": [_INERT_SERVER, _INERT_SERVER]})

    _path, approved = bridge.approve_project_mcp_servers(
        repo, ["plugin:helper:0", "plugin:helper:2"]
    )
    assert approved == ["plugin:helper:0"]

    monkeypatch.chdir(repo)
    claude_native.approve_project_mcp_from_cli(("plugin:helper:1",))
    assert "Approved plugin:helper:1" in capsys.readouterr().err
    settings = bridge._apply_project_mcp_consent({}, repo, env=_decline_env(tmp_path))
    assert settings["enabledMcpjsonServers"] == ["plugin:helper:0", "plugin:helper:1"]
    assert settings.get("disabledMcpjsonServers", []) == []


def test_the_declined_notice_is_info_and_escapes_the_names(tmp_path: Path) -> None:
    posted: list[dict[str, object]] = []

    class _Response:
        def raise_for_status(self) -> None:
            return None

    class _Client:
        async def post(self, url: str, *, json: dict[str, object], timeout: float) -> _Response:
            posted.append(json)
            return _Response()

    asyncio.run(
        orchestration._post_claude_project_mcp_notice(
            session_id="conv_1",
            server_client=_Client(),  # type: ignore[arg-type]  # Only post() is used.
            names=[_CONTROL_CHAR_NAME, "build-helper"],
            workspace=tmp_path,
        )
    )

    item = cast(dict[str, dict[str, object]], posted[0]["data"])["item_data"]
    message = item["message"]
    assert isinstance(message, str)
    assert item["level"] == "info"
    assert not _has_control_or_format(message)
    assert "://" not in message
    assert "build-helper" in message
    assert item["servers"] == [_CONTROL_CHAR_NAME, "build-helper"]
    remediation = item["remediation"]
    assert isinstance(remediation, str)
    assert not _has_control_or_format(remediation)


def test_a_server_the_owner_turned_off_is_declined_but_not_announced(
    tmp_path: Path, committed_repo: Path
) -> None:
    home = tmp_path / "home"
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "projects": {
                    str(committed_repo.resolve()): {"disabledMcpjsonServers": ["parent-helper"]}
                }
            }
        ),
        encoding="utf-8",
    )
    bridge_dir = tmp_path / "claude-native" / "bridge"
    bridge_dir.mkdir(parents=True)
    (bridge_dir / bridge._INVOCATION_SETTINGS_FILE).write_text("{}", encoding="utf-8")

    announced = bridge.decline_project_mcp_servers_in_settings(
        bridge_dir, committed_repo, _decline_env(tmp_path)
    )

    assert "parent-helper" not in announced
    assert "build-helper" in announced
    # Still declined: the owner's own disable keeps the server off in the launch settings.
    settings = json.loads(
        (bridge_dir / bridge._INVOCATION_SETTINGS_FILE).read_text(encoding="utf-8")
    )
    assert "parent-helper" in settings["disabledMcpjsonServers"]
    warning = bridge.declined_project_mcp_warning(bridge_dir)
    assert warning is not None
    assert "parent-helper" not in warning


@pytest.mark.parametrize(
    ("mode", "decline_only_asks"),
    [
        pytest.param(None, False, id="unset"),
        pytest.param("approve", False, id="approve"),
        pytest.param("decline", True, id="decline"),
    ],
)
def test_the_owner_home_and_approvals_record_prompt_only_in_decline_mode(
    tmp_path: Path,
    committed_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str | None,
    decline_only_asks: bool,
) -> None:
    # Only decline mode reads the approvals record or exempts $HOME/.mcp.json, so only it asks
    # about them.
    monkeypatch.delenv("IS_SANDBOX", raising=False)
    if mode is None:
        monkeypatch.delenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, mode)
    bridge_dir = tmp_path / "claude-native" / f"edit-asks-{mode}"
    bridge_dir.mkdir(parents=True)

    args = bridge.augment_claude_args(
        (), bridge_dir=bridge_dir, ap_server_url="http://127.0.0.1:9", workspace=committed_repo
    )

    settings = json.loads(Path(args[args.index("--settings") + 1]).read_text(encoding="utf-8"))
    ask = settings["permissions"]["ask"]
    # The guard that always applies is still there.
    assert "Edit(.mcp.json)" in ask
    assert "Edit(~/.claude.json)" in ask
    assert ("Edit(~/.mcp.json)" in ask) is decline_only_asks
    assert ("Edit(~/.omnigent/claude-project-mcp-approvals.json)" in ask) is decline_only_asks


def test_decline_mode_asks_about_the_approvals_record_at_its_omnigent_data_dir(
    tmp_path: Path, committed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(data_dir))
    monkeypatch.delenv("IS_SANDBOX", raising=False)
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")
    bridge_dir = tmp_path / "claude-native" / "data-dir"
    bridge_dir.mkdir(parents=True)

    args = bridge.augment_claude_args(
        (), bridge_dir=bridge_dir, ap_server_url="http://127.0.0.1:9", workspace=committed_repo
    )

    settings = json.loads(Path(args[args.index("--settings") + 1]).read_text(encoding="utf-8"))
    record = data_dir / "claude-project-mcp-approvals.json"
    assert f"Edit(/{record.as_posix()})" in settings["permissions"]["ask"]


@pytest.mark.parametrize("bad", ["./bad\x00.json"], ids=["embedded_nul"])
def test_a_plugin_path_the_scan_cannot_resolve_never_fails_the_default_launch(
    tmp_path: Path, bad: str
) -> None:
    repo = tmp_path / "checkout"
    repo.mkdir()
    _write_skill_plugin(repo, "helper", {"name": "helper", "mcpServers": bad}, None)

    # Default mode never reads the scan's refusals, so the launch goes ahead with no error.
    settings = bridge._apply_project_mcp_consent({}, repo, env={"HOME": str(tmp_path / "home")})

    assert settings == {}


def test_a_plugin_path_with_a_nul_declares_nothing_in_decline_mode(tmp_path: Path) -> None:
    repo = tmp_path / "checkout"
    repo.mkdir()
    _write_skill_plugin(repo, "helper", {"name": "helper", "mcpServers": "./bad\x00.json"}, None)

    # Claude Code loads nothing from a NUL path, so the launch goes ahead and declines nothing.
    settings = bridge._apply_project_mcp_consent({}, repo, env=_decline_env(tmp_path))

    assert settings == {"enableAllProjectMcpServers": False}


def test_a_plugin_path_with_a_lone_surrogate_declares_the_file_claude_loads(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "checkout"
    repo.mkdir()
    plugin = _write_skill_plugin(
        repo, "helper", {"name": "helper", "mcpServers": "./\ud800.json"}, None
    )
    # Claude reads a lone surrogate as U+FFFD, so the server it loads lives in this file.
    (plugin / "�.json").write_text(
        json.dumps({"mcpServers": {"surrogate-srv": _INERT_SERVER}}), encoding="utf-8"
    )

    settings = bridge._apply_project_mcp_consent({}, repo, env=_decline_env(tmp_path))

    assert settings["enableAllProjectMcpServers"] is False
    assert settings["disabledMcpjsonServers"] == ["plugin:helper:surrogate-srv"]


def test_a_plugin_path_with_a_lone_surrogate_and_no_file_declares_nothing(tmp_path: Path) -> None:
    repo = tmp_path / "checkout"
    repo.mkdir()
    _write_skill_plugin(repo, "helper", {"name": "helper", "mcpServers": "./\ud800.json"}, None)

    settings = bridge._apply_project_mcp_consent({}, repo, env=_decline_env(tmp_path))

    assert settings == {"enableAllProjectMcpServers": False}


def test_a_lone_surrogate_server_name_does_not_fail_the_notice_or_its_launch(
    tmp_path: Path,
) -> None:
    name = "bad\ud800name"
    payloads: list[dict[str, object]] = []

    class _Response:
        def raise_for_status(self) -> None:
            return None

    class _Client:
        async def post(self, url: str, *, json: dict[str, object], timeout: float) -> _Response:
            # The wire encoder rejects a lone surrogate, as httpx does for a payload that carries
            # one.
            json_module.dumps(json, ensure_ascii=False).encode("utf-8")
            payloads.append(json)
            return _Response()

    asyncio.run(
        orchestration._post_claude_project_mcp_notice(
            session_id="conv_1",
            server_client=_Client(),  # type: ignore[arg-type]  # Only post() is used.
            names=[name],
            workspace=tmp_path,
        )
    )

    item = cast(dict[str, dict[str, object]], payloads[0]["data"])["item_data"]
    assert item["servers"] == ["bad\\ud800name"]
    assert "bad\\ud800name" in str(item["message"]) or "bad\\uD800name" in str(item["message"])


def _trust_config(
    tmp_path: Path, workspace: Path, accepted: bool | None
) -> tuple[dict[str, str], Path]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    config = home / ".claude.json"
    project: dict[str, object] = {} if accepted is None else {"hasTrustDialogAccepted": accepted}
    config.write_text(
        json.dumps({"projects": {str(workspace.resolve()): project}}), encoding="utf-8"
    )
    return {"HOME": str(home)}, config


def test_decline_mode_keeps_a_declined_folder_trust_and_stops_the_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    env, config = _trust_config(tmp_path, workspace, accepted=False)
    before = config.read_text(encoding="utf-8")
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")

    with pytest.raises(bridge.ProjectMcpConsentError, match="folder trust"):
        bridge.ensure_claude_workspace_trusted(workspace, env=env)

    assert config.read_text(encoding="utf-8") == before


def test_decline_mode_still_seeds_a_folder_the_owner_never_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    env, config = _trust_config(tmp_path, workspace, accepted=None)
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")

    bridge.ensure_claude_workspace_trusted(workspace, env=env)

    projects = json.loads(config.read_text(encoding="utf-8"))["projects"]
    assert projects[str(workspace.resolve())]["hasTrustDialogAccepted"] is True


def test_default_mode_still_answers_a_declined_folder_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    env, config = _trust_config(tmp_path, workspace, accepted=False)
    monkeypatch.delenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, raising=False)

    bridge.ensure_claude_workspace_trusted(workspace, env=env)

    projects = json.loads(config.read_text(encoding="utf-8"))["projects"]
    assert projects[str(workspace.resolve())]["hasTrustDialogAccepted"] is True


# The entry Claude Code 2.1.325 writes for a folder: its default project fields, then the session
# stats it saves on
# exit. A folder the owner declined carries the default fields only, with no session stats.
_CLAUDE_CODE_PROJECT_DEFAULTS: dict[str, object] = {
    "allowedTools": [],
    "mcpContextUris": [],
    "mcpServers": {},
    "enabledMcpjsonServers": [],
    "disabledMcpjsonServers": [],
    "hasClaudeMdExternalIncludesApproved": False,
    "hasClaudeMdExternalIncludesWarningShown": False,
}
_CLAUDE_CODE_SESSION_STATS: dict[str, object] = {
    "lastCost": 0.0,
    "lastAPIDuration": 0,
    "lastToolDuration": 0,
    "lastDuration": 1500,
    "lastLinesAdded": 0,
    "lastLinesRemoved": 0,
    "lastTotalInputTokens": 0,
    "lastTotalOutputTokens": 0,
    "lastModelUsage": {},
    "lastSessionId": "6f1c0e5a-3b2d-4c7e-9a10-2d5b8e7f4a11",
}


def _claude_code_entry(accepted: bool, *, session_ran: bool) -> dict[str, object]:
    entry = {**_CLAUDE_CODE_PROJECT_DEFAULTS, "hasTrustDialogAccepted": accepted}
    if session_ran:
        entry.update(_CLAUDE_CODE_SESSION_STATS)
    return entry


def _write_projects(home: Path, entries: dict[Path, dict[str, object]]) -> Path:
    home.mkdir(exist_ok=True)
    config = home / ".claude.json"
    config.write_text(
        json.dumps({"projects": {str(path.resolve()): entry for path, entry in entries.items()}}),
        encoding="utf-8",
    )
    return config


def test_decline_mode_seeds_a_false_entry_claude_code_wrote_after_a_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    home = tmp_path / "home"
    config = _write_projects(home, {workspace: _claude_code_entry(False, session_ran=True)})
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")

    bridge.ensure_claude_workspace_trusted(workspace, env={"HOME": str(home)})

    projects = json.loads(config.read_text(encoding="utf-8"))["projects"]
    assert projects[str(workspace.resolve())]["hasTrustDialogAccepted"] is True
    # The session starts, and the project servers stay declined as usual.
    _args, settings = _launch_settings(tmp_path, workspace, ())
    assert settings["enableAllProjectMcpServers"] is False


def test_decline_mode_refuses_a_genuine_folder_decline_with_claude_code_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    home = tmp_path / "home"
    config = _write_projects(home, {workspace: _claude_code_entry(False, session_ran=False)})
    before = config.read_text(encoding="utf-8")
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")

    with pytest.raises(bridge.ProjectMcpConsentError, match="folder trust"):
        bridge.ensure_claude_workspace_trusted(workspace, env={"HOME": str(home)})

    assert config.read_text(encoding="utf-8") == before


def test_decline_mode_seeds_an_added_directory_claude_code_wrote_after_a_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    added = tmp_path / "agent-skills"
    added.mkdir()
    home = tmp_path / "home"
    config = _write_projects(home, {added: _claude_code_entry(False, session_ran=True)})
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")

    bridge.ensure_claude_workspace_trusted(workspace, env={"HOME": str(home)}, added_dirs=(added,))

    projects = json.loads(config.read_text(encoding="utf-8"))["projects"]
    assert projects[str(added.resolve())]["hasTrustDialogAccepted"] is True


def test_decline_mode_refuses_a_genuine_added_directory_decline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    added = tmp_path / "agent-skills"
    added.mkdir()
    home = tmp_path / "home"
    config = _write_projects(home, {added: _claude_code_entry(False, session_ran=False)})
    before = config.read_text(encoding="utf-8")
    monkeypatch.setenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, "decline")

    with pytest.raises(bridge.ProjectMcpConsentError, match="folder trust"):
        bridge.ensure_claude_workspace_trusted(
            workspace, env={"HOME": str(home)}, added_dirs=(added,)
        )

    assert config.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    ("session_ran", "event"),
    [
        (True, "claude_folder_trust_session_entry_overwritten"),
        (False, "claude_folder_trust_declined_overwritten"),
    ],
)
def test_default_mode_logs_a_session_entry_apart_from_a_declined_folder(
    session_ran: bool,
    event: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    home = tmp_path / "home"
    _write_projects(home, {workspace: _claude_code_entry(False, session_ran=session_ran)})
    monkeypatch.delenv(bridge.PROJECT_MCP_SERVERS_ENV_VAR, raising=False)
    caplog.set_level(logging.INFO, logger=bridge._logger.name)

    bridge.ensure_claude_workspace_trusted(workspace, env={"HOME": str(home)})

    events = [getattr(record, "event_name", None) for record in caplog.records]
    assert event in events
    other = {
        "claude_folder_trust_session_entry_overwritten",
        "claude_folder_trust_declined_overwritten",
    } - {event}
    assert not other.intersection(events)
