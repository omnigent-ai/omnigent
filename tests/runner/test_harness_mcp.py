"""The runner's harness-MCP bridge, tested against real configuration and servers."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.host.mcp_inventory import ClaudeLaunchSelection
from omnigent.runner import harness_mcp
from tests._helpers.claude_plugins import install_claude_plugin
from tests._helpers.live_server import reserve_port
from tests._helpers.polling import poll_until, poll_until_async
from tests.runner.harness_mcp_stub import (
    HARNESS_TOOL_NAMES,
    PAGINATING_SERVER_SOURCE,
    StubMcpServer,
    record_codex_launch,
    spawn_http_stub,
    write_stub_script,
)

GITHUB_SCHEMA_NAMES = HARNESS_TOOL_NAMES

HARNESS_KEY_ENV = "OMNIGENT_RUNNER_MCP_DISABLED_SERVERS_ACTIVE_HARNESSES"


@pytest.fixture(autouse=True)
def _reap_spawned_stubs():
    """Own every stub this module spawns: stop and reap them after each test."""
    from tests.runner.harness_mcp_stub import reap_spawned_stubs

    yield
    reap_spawned_stubs()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated home, config root and admission state the test writes."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.delenv(HARNESS_KEY_ENV, raising=False)
    # A developer's proxy or certificate settings must not make HTTP cases decline.
    for key in harness_mcp._TRANSPORT_ENV:
        monkeypatch.delenv(key, raising=False)
    # Machine-wide layers a session must not inherit: the enterprise Claude config and
    # the system and managed Codex configs.
    from omnigent.host import mcp_inventory

    monkeypatch.setattr(mcp_inventory, "_managed_mcp_paths", lambda: (tmp_path / "managed",))
    monkeypatch.setattr(
        "omnigent.mcp_disabled_servers.CODEX_SYSTEM_CONFIG_PATH",
        tmp_path / "system-codex.toml",
    )
    monkeypatch.setattr(
        "omnigent.mcp_disabled_servers.CODEX_MANAGED_CONFIG_PATH",
        tmp_path / "managed-codex.toml",
    )
    return home


@pytest.fixture
def stubs(tmp_path: Path):
    """Stub servers named per config entry; the script runs once for the file."""
    script = write_stub_script(tmp_path)

    def make(name: str) -> StubMcpServer:
        return StubMcpServer(tmp_path, name, script)

    return SimpleNamespace(make=make, script=script)


def _launch_env(home: Path) -> dict[str, str]:
    """The session's launch environment, as a plain Claude terminal would have it.

    Carries every SDK default variable: the stdio transport fills any default
    an exact environment omits, so a reproducible session environment is
    complete with respect to them.
    """
    from omnigent.tools.mcp import _refuse_sdk_default_gap

    env = {"HOME": str(home), "PATH": os.environ.get("PATH", "")}
    for key in ("LOGNAME", "SHELL", "TERM", "USER"):
        if key in os.environ:
            env[key] = os.environ[key]
    _refuse_sdk_default_gap(env)
    return env


def _complete_launch_env(**overrides: str) -> dict[str, str]:
    """A launch environment completed with the SDK defaults it must carry."""
    from omnigent.tools.mcp import _refuse_sdk_default_gap

    env = _launch_env(Path.home())
    env.update(overrides)
    _refuse_sdk_default_gap(env)
    return env


def _write_claude_servers(home: Path, servers: dict[str, Any]) -> None:
    (home / ".claude.json").write_text(json.dumps({"mcpServers": servers}))


async def test_a_session_sees_only_its_own_harness_servers_for_the_source(
    home, tmp_path, stubs
) -> None:
    # The source may appear anywhere in a server name, case-insensitively, and jira also
    # matches Atlassian-named servers.
    assert harness_mcp.server_matches_source("github", "github")
    assert harness_mcp.server_matches_source("team-github", "GitHub")
    assert harness_mcp.server_matches_source("team-atlassian", "jira")
    assert not harness_mcp.server_matches_source("team-atlassian", "github")
    assert not harness_mcp.server_matches_source("slack", "github")

    github, slack = stubs.make("github"), stubs.make("slack")
    codex_github = stubs.make("codex-github")
    _write_claude_servers(home, {"github": github.stdio_entry(), "slack": slack.stdio_entry()})
    codex_home = home / ".codex"
    codex_home.mkdir()
    entry = codex_github.stdio_entry()
    env_lines = "\n".join(f'{key} = "{value}"' for key, value in entry["env"].items())
    (codex_home / "config.toml").write_text(
        f'[mcp_servers.codex-github]\ncommand = "{entry["command"]}"\n'
        f'args = ["-I", "{entry["args"][1]}"]\n[mcp_servers.codex-github.env]\n{env_lines}\n'
    )
    project = tmp_path / "project"
    project.mkdir()

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=project,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )

    # Only the session's own harness's github server is listed, under the harness prefix;
    # the Slack server does not serve the source, and Codex's server of another harness
    # is never started at all.
    assert failures == {}
    assert [schema["name"] for schema in schemas] == GITHUB_SCHEMA_NAMES
    assert schemas[0]["parameters"]["required"] == ["query"]
    assert github.calls() == []
    assert not slack.log.exists()
    assert not codex_github.log.exists()
    # Process evidence, not just the log: excluded servers never started.
    assert slack.startups() == [] and slack.pid() is None
    assert codex_github.startups() == [] and codex_github.pid() is None
    await poll_until_async(lambda: not github.alive(), timeout_s=15)


async def test_a_session_launch_env_selects_its_own_config(home, tmp_path, stubs) -> None:
    # The ambient home holds one github server; the session's terminal runs with a
    # CLAUDE_CONFIG_DIR of its own, holding another. The check resolves the session's
    # server only, and the ambient one is never started.
    ambient, session = stubs.make("ambient"), stubs.make("session")
    _write_claude_servers(home, {"github": ambient.stdio_entry()})
    session_dir = tmp_path / "session-config"
    session_dir.mkdir()
    _write_claude_servers(session_dir, {"github": session.stdio_entry()})
    project = tmp_path / "project"
    project.mkdir()

    # The two servers answer with distinguishable outputs, so the selected identity
    # is proven by the call, not by the identical schema names.
    ambient.set_mode("output", "ambient-answer")
    session.set_mode("output", "session-answer")
    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=project,
        codex_home=None,
        claude_launch_env=_complete_launch_env(HOME=str(home), CLAUDE_CONFIG_DIR=str(session_dir)),
    )

    assert failures == {}
    assert [schema["name"] for schema in schemas] == GITHUB_SCHEMA_NAMES
    output = await harness_mcp.call_harness_tool(
        "github",
        "harness_mcp__github__search_issues",
        {"query": "is:issue"},
        harness="claude-native",
        cwd=project,
        codex_home=None,
        claude_launch_env=_complete_launch_env(HOME=str(home), CLAUDE_CONFIG_DIR=str(session_dir)),
    )
    assert output == "session-answer"
    # The session's server answered; the ambient one never started (no startup
    # pid, not merely no calls).
    assert [call["arguments"]["query"] for call in session.calls()] == ["is:issue"]
    assert ambient.pid() is None
    assert not ambient.log.exists()


async def test_a_session_token_differs_from_the_runner_environment(
    home, tmp_path, stubs, monkeypatch
) -> None:
    # The runner's environment has one SOURCE_TOKEN; the session's terminal has another
    # (and the unset case has none). The server's env expansion and its subprocess
    # environment read the session's, never the runner's.
    monkeypatch.setenv("SOURCE_TOKEN", "runner-token")
    monkeypatch.setenv("RUNNER_ONLY_MARKER", "runner-leak")
    github = stubs.make("github")
    observed = tmp_path / "observed-token"
    marker = tmp_path / "observed-marker"
    project = tmp_path / "project"
    project.mkdir()
    entry = github.token_entry(observed)
    environment = dict(entry["env"])
    environment["STUB_MARKER_OBSERVE"] = str(marker)
    _write_claude_servers(home, {"github": {**entry, "env": environment}})

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=project,
        codex_home=None,
        claude_launch_env=_complete_launch_env(HOME=str(home), SOURCE_TOKEN="session-token"),
    )

    # The subprocess observed the session's token, not the runner's — and a
    # variable the session unset stayed unset, instead of the runner's value
    # leaking back in through the merged environment.
    assert failures == {}
    assert observed.read_text() == "session-token"
    assert marker.read_text() == "<unset>"

    # An exact environment that omits an SDK default cannot be reproduced — the
    # SDK would fill the runner's value into the gap — so the server is refused
    # before any child starts, with the gap named.
    from omnigent.tools.mcp import _refuse_sdk_default_gap

    gap_env = {"HOME": str(home), "SOURCE_TOKEN": "session-token"}
    with pytest.raises(ValueError, match="PATH"):
        _refuse_sdk_default_gap(gap_env)

    # With the variable absent from the session's environment, the entry cannot be
    # configured at all: the listing reports it and never starts a process.
    observed.unlink()
    observed2 = tmp_path / "observed-token-2"
    github2 = stubs.make("github-2")
    _write_claude_servers(home, {"github": github2.token_entry(observed2)})

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=project,
        codex_home=None,
        claude_launch_env={"HOME": str(home)},  # no SOURCE_TOKEN: the runner's is not used
    )

    assert schemas == []
    assert failures == {"github": "has an unsupported configuration"}
    assert github2.pid() is None


@pytest.mark.parametrize(
    ("user_env", "project_env", "expected"),
    [
        pytest.param({"SOURCE_TOKEN": "settings-token"}, None, "settings-token", id="applied"),
        pytest.param(
            {"SOURCE_TOKEN": "user-token"},
            {"SOURCE_TOKEN": "project-token"},
            "settings layers set SOURCE_TOKEN to different values",
            id="conflicting-layers",
        ),
        pytest.param(
            {"HOME": "/elsewhere"},
            None,
            "Claude settings move the session's configuration",
            id="moves-home",
        ),
    ],
)
async def test_claude_settings_env_reaches_the_server_or_declines(
    home, tmp_path, stubs, user_env, project_env, expected
) -> None:
    # Claude applies its settings' env inside the CLI, where the process environment
    # the check reads does not show it: a server must see those values too. Layers
    # that disagree on a value, or settings that move the configuration the listing
    # was read from, cannot be reproduced, so the listing declines and nothing starts.
    github = stubs.make("github")
    observed = tmp_path / "observed-token"
    project = tmp_path / "project"
    (project / ".claude").mkdir(parents=True)
    _write_claude_servers(home, {"github": github.token_entry(observed)})
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"env": user_env}))
    if project_env is not None:
        (project / ".claude" / "settings.json").write_text(json.dumps({"env": project_env}))

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=project,
        codex_home=None,
        claude_launch_env=_complete_launch_env(HOME=str(home), SOURCE_TOKEN="process-token"),
    )

    if expected.endswith("-token"):
        assert failures == {}
        assert observed.read_text() == expected
    else:
        assert schemas == []
        assert expected in failures["session"]
        assert github.pid() is None


async def test_an_http_server_declines_when_the_sessions_proxy_differs(home, tmp_path) -> None:
    # The check's HTTP client follows the runner's proxy and certificate settings; a
    # session routed through another proxy could reach the source by another path, so
    # its HTTP server is reported, never contacted.
    _write_claude_servers(home, {"github": {"type": "http", "url": "https://mcp.example.test/"}})

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=tmp_path,
        codex_home=None,
        claude_launch_env=_complete_launch_env(
            HOME=str(home), HTTPS_PROXY="http://proxy.example.test:3128"
        ),
    )

    assert schemas == []
    assert failures == {
        "github": "its session's proxy or certificate settings differ from the runner's"
    }


async def test_a_claude_project_disable_excludes_its_server(home, tmp_path, stubs) -> None:
    # Claude's own per-project disable list — what `/mcp disable` writes under
    # projects[<cwd>].disabledMcpServers — excludes the server: the launch refuses
    # to connect it, so the listing never starts it, exactly like a saved disable.
    github = stubs.make("github")
    _write_claude_servers(home, {"github": github.stdio_entry()})
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {"github": github.stdio_entry()},
                "projects": {
                    str(tmp_path.resolve()): {"disabledMcpServers": ["github"]},
                    os.path.realpath(tmp_path): {"disabledMcpServers": ["github"]},
                },
            }
        )
    )

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=tmp_path,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )

    assert schemas == []
    assert failures == {}
    assert github.pid() is None


@pytest.mark.parametrize(
    "approval_metadata",
    ["entry", "no-map", "no-config"],
)
async def test_an_unapproved_project_file_server_is_not_started(
    home, tmp_path, stubs, approval_metadata
) -> None:
    # A project `.mcp.json` server the launch never approved — not in
    # enabledMcpjsonServers and no enableAllProjectMcpServers — is one Claude
    # would ask about at startup; the check cannot reproduce that answer, so it
    # never starts the server. Missing approval metadata (no user config, no
    # projects map, no matching project entry) is an empty approval set, not
    # approval. With the launch's enable-all setting the same server is
    # approved and listed.
    github = stubs.make("github")
    project = tmp_path / "project"
    project.mkdir()
    (project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"github": github.stdio_entry()}})
    )
    if approval_metadata == "entry":
        (home / ".claude.json").write_text(
            json.dumps(
                {
                    "projects": {
                        str(project.resolve()): {},
                        os.path.realpath(project): {},
                    }
                }
            )
        )
    elif approval_metadata == "no-map":
        (home / ".claude.json").write_text(json.dumps({"other": {}}))

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=project,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )
    assert schemas == []
    assert failures == {}
    assert github.startups() == [], "no process ever started"
    assert github.pid() is None

    if approval_metadata != "entry":
        return

    approved = ClaudeLaunchSelection(settings_layers=({"enableAllProjectMcpServers": True},))
    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=project,
        codex_home=None,
        claude_launch_env=_launch_env(home),
        claude_selection=approved,
    )
    assert failures == {}
    assert [schema["name"] for schema in schemas] == GITHUB_SCHEMA_NAMES
    assert github.pid() is not None


async def test_a_duplicate_server_name_declines_the_listing(home, tmp_path, stubs) -> None:
    # A user-level github server and a same-named project override disagree on which
    # layer wins; the listing refuses rather than answer from whichever came first.
    user = stubs.make("user-github")
    _write_claude_servers(home, {"github": user.stdio_entry()})
    project = tmp_path / "project"
    project.mkdir()
    (project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"github": {"command": "/bin/sh", "args": []}}})
    )

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=project,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )

    assert schemas == []
    assert failures == {"github": "is configured in more than one layer"}
    # Neither layer's server was started, and a call never first-matches one.
    assert user.pid() is None
    with pytest.raises(LookupError):
        await harness_mcp.call_harness_tool(
            "github",
            "harness_mcp__github__search_issues",
            {"query": "is:issue"},
            harness="claude-native",
            cwd=project,
            codex_home=None,
            claude_launch_env=_launch_env(home),
        )


async def test_an_entry_that_cannot_be_configured_is_reported_not_started(
    home, tmp_path, stubs
) -> None:
    # Both entries name a real stub server, so a start would be observable: one
    # has a transport the connection layer does not support, the other a
    # variable it cannot resolve. Neither process ever starts.
    weird = stubs.make("github-weird")
    missing = stubs.make("github-missing")
    _write_claude_servers(
        home,
        {
            "github-weird": {**weird.stdio_entry(), "type": "weird"},
            "github-missing": {
                **missing.stdio_entry(),
                "env": {**missing.stdio_entry()["env"], "TOKEN": "${MISSING}"},
            },
        },
    )

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=tmp_path,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )

    assert schemas == []
    assert failures == {
        "github-weird": "has an unsupported configuration",
        "github-missing": "has an unsupported configuration",
    }
    # Nothing was started: no pid was recorded and no call was served.
    assert weird.pid() is None
    assert missing.pid() is None
    assert not weird.log.exists()
    assert not missing.log.exists()


def _write_codex_home(home: Path, tables: str) -> Path:
    codex_home = home / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(tables)
    record_codex_launch(codex_home)
    return codex_home


@pytest.mark.parametrize(
    "project_servers",
    [pytest.param('[mcp_servers.github]\ncommand = "/bin/sh"\n', id="own-name")],
)
async def test_a_codex_home_with_layers_beyond_its_table_declines(
    home, tmp_path, project_servers
) -> None:
    # A trusted project layer also defines servers of its own names, so the
    # whole listing refuses. A layer that redefines or disables the private
    # table's own entries — the same name — is covered by
    # ``test_a_codex_layer_redefining_a_private_entry_declines``, at both trust
    # sources.
    project = tmp_path / "project"
    project.mkdir()
    (project / ".codex").mkdir()
    (project / ".codex" / "config.toml").write_text(project_servers)
    codex_home = _write_codex_home(
        home,
        '[mcp_servers.reports]\ncommand = "/bin/sh"\n\n[projects]\n'
        f'"{project.resolve()}" = {{trust_level = "trusted"}}\n',
    )

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="codex-native",
        cwd=project,
        codex_home=codex_home,
        claude_launch_env=None,
    )

    assert schemas == []
    assert "layers beyond the session home" in failures["session"]


@pytest.mark.parametrize(
    ("project_entry", "trust_source"),
    [
        pytest.param('url = "https://other.example.test/mcp"', "home", id="same-name-override"),
        pytest.param('enabled = false\ncommand = "/bin/sh"', "home", id="same-name-disabled"),
        pytest.param(
            'url = "https://other.example.test/mcp"', "system", id="system-trust-override"
        ),
        pytest.param('enabled = false\ncommand = "/bin/sh"', "system", id="system-trust-disable"),
    ],
)
async def test_a_codex_layer_redefining_a_private_entry_declines(
    home, tmp_path, project_entry, trust_source
) -> None:
    # A trusted layer can redefine an entry the private table already names — another
    # URL, or a disable — without adding any new name, so the private reading alone can
    # no longer stand in for the session's effective set. Trust can come from the
    # system configuration alone, which names no server of its own: the project
    # layer is discovered from the same merged configuration the launch reads.
    from omnigent.mcp_disabled_servers import CODEX_SYSTEM_CONFIG_PATH

    project = tmp_path / "project"
    project.mkdir()
    (project / ".codex").mkdir()
    (project / ".codex" / "config.toml").write_text(f"[mcp_servers.github]\n{project_entry}\n")
    if trust_source == "home":
        home_config = (
            '[mcp_servers.github]\ncommand = "/bin/sh"\n\n[projects]\n'
            f'"{project.resolve()}" = {{trust_level = "trusted"}}\n'
        )
    else:
        home_config = '[mcp_servers.github]\ncommand = "/bin/sh"\n'
        CODEX_SYSTEM_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CODEX_SYSTEM_CONFIG_PATH.write_text(
            f'[projects]\n"{project.resolve()}" = {{trust_level = "trusted"}}\n'
        )
    codex_home = _write_codex_home(home, home_config)

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="codex-native",
        cwd=project,
        codex_home=codex_home,
        claude_launch_env=None,
    )

    assert schemas == []
    assert "layers beyond the session home" in failures["session"]


@pytest.mark.parametrize(
    ("config", "reason"),
    [
        pytest.param("[mcp_servers.unterminated\n", "no readable config", id="invalid-toml"),
        pytest.param(None, "no readable config", id="no-config"),
        pytest.param("", None, id="empty-config"),
    ],
)
async def test_an_unreadable_codex_home_declines(home, tmp_path, config, reason) -> None:
    # A home with no config yet, or an unparsable one, cannot certify the
    # session's servers; an empty table resolves and simply holds none.
    codex_home = home / "codex-home"
    codex_home.mkdir()
    record_codex_launch(codex_home)
    if config is not None:
        (codex_home / "config.toml").write_text(config)

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="codex-native",
        cwd=tmp_path,
        codex_home=codex_home,
        claude_launch_env=None,
    )

    assert schemas == []
    if reason is None:
        assert failures == {}
    else:
        assert reason in failures["session"]


async def test_an_inheritance_allowlist_admits_only_named_identities(
    home, tmp_path, monkeypatch, stubs
) -> None:
    # Strict inheritance allows the bare github name; the same-named plugin server's
    # canonical identity is not on the allowlist, so its process never starts.
    github, plugin = stubs.make("github"), stubs.make("plugin-github")
    _write_claude_servers(home, {"github": github.stdio_entry()})
    install_claude_plugin(home, "tools@local", {"github": plugin.stdio_entry()})
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"tools@local": True}})
    )
    config_home = Path(os.environ["OMNIGENT_CONFIG_HOME"])
    config_home.mkdir(parents=True, exist_ok=True)
    (config_home / "config.yaml").write_text("mcp:\n  inherit: false\n  allow:\n    - github\n")

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=tmp_path,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )

    assert failures == {}
    # The ordinary server is listed and started; the same-named plugin server is not.
    assert [schema["name"] for schema in schemas] == GITHUB_SCHEMA_NAMES
    assert not plugin.log.exists()
    # Process evidence, not just the log: the excluded plugin server never started.
    assert plugin.startups() == [] and plugin.pid() is None


async def test_a_saved_disable_excludes_the_server_without_a_failure(
    home, tmp_path, monkeypatch, stubs
) -> None:
    github = stubs.make("github")
    _write_claude_servers(home, {"github": github.stdio_entry()})
    config_home = Path(os.environ["OMNIGENT_CONFIG_HOME"])
    config_home.mkdir(parents=True, exist_ok=True)
    (config_home / "mcp-disabled-servers.json").write_text(
        json.dumps({"version": 1, "disabled": [{"harness": "claude", "server": "github"}]})
    )
    monkeypatch.setenv(HARNESS_KEY_ENV, '["claude"]')

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=tmp_path,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )

    # A saved disable is silent: the session's launch never loads the server.
    assert schemas == []
    assert failures == {}
    assert not github.log.exists()
    assert github.startups() == [], "no process ever started"
    assert github.pid() is None


async def test_one_servers_failure_does_not_hide_another_servers_tools(
    home, tmp_path, stubs
) -> None:
    github = stubs.make("github")
    _write_claude_servers(
        home,
        {
            "github": github.stdio_entry(),
            "team-github": {"command": "/bin/sh", "args": ["-c", "exit 1"], "env": {}},
        },
    )

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=tmp_path,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )

    # The failed server makes the listing inconclusive for the check; the surviving
    # server's schemas are still reported, and it answers a call.
    assert failures == {"team-github": "could not be reached"}
    assert [schema["name"] for schema in schemas] == GITHUB_SCHEMA_NAMES
    github.set_mode("output", "stub-output")
    output = await harness_mcp.call_harness_tool(
        "github",
        "harness_mcp__github__search_issues",
        {"query": "is:issue"},
        harness="claude-native",
        cwd=tmp_path,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )
    assert output == "stub-output"


async def test_each_check_opens_and_closes_its_own_connection(home, tmp_path, stubs) -> None:
    # Request-scoped connections: each check opens its matching server, lists
    # or calls, and closes it before the route returns — so no child process
    # and no background task remain after a check, on every path. A later
    # check opens a fresh process, and a changed configuration is simply the
    # next fresh open.
    github = stubs.make("github")
    entry = github.stdio_entry()
    _write_claude_servers(home, {"github": entry})

    tasks_before = len(asyncio.all_tasks())
    first, first_failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=tmp_path,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )
    assert first_failures == {}
    assert [schema["name"] for schema in first] == GITHUB_SCHEMA_NAMES
    first_pid = github.pid()
    assert first_pid is not None
    # The connection is closed with the request: the child is reaped and no
    # background task remains.
    await poll_until_async(lambda: not github.alive(pid=first_pid), timeout_s=15)
    assert github.startups() == [first_pid], "one process per check, already gone"
    assert len(asyncio.all_tasks()) == tasks_before, "no task outlives the check"

    # A second check opens its own process and closes it again.
    second, second_failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=tmp_path,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )
    assert second_failures == {}
    assert [schema["name"] for schema in second] == GITHUB_SCHEMA_NAMES
    second_pid = github.pid()
    assert second_pid not in (None, first_pid)
    await poll_until_async(lambda: not github.alive(pid=second_pid), timeout_s=15)

    # A changed configuration is the next fresh open, nothing to reconnect.
    changed = {**github.stdio_entry(), "args": [*github.stdio_entry()["args"], "--changed"]}
    _write_claude_servers(home, {"github": changed})
    third, third_failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=tmp_path,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )
    assert third_failures == {}
    assert [schema["name"] for schema in third] == GITHUB_SCHEMA_NAMES
    assert github.pid() not in (None, first_pid, second_pid)
    await poll_until_async(lambda: not github.alive(), timeout_s=15)


async def test_a_connection_is_keyed_by_its_transport_too(home, tmp_path, stubs) -> None:
    # One HTTP stub serves the entry; switching the same URL to the legacy SSE
    # transport selects that transport for the next request.
    github = stubs.make("github")
    with reserve_port() as held:
        stub_port = held.getsockname()[1]
    entry = {"url": f"http://127.0.0.1:{stub_port}/mcp", "type": "streamable-http"}
    _write_claude_servers(home, {"github": entry})
    server = spawn_http_stub(github, stub_port)
    try:
        first, first_failures = await harness_mcp.list_harness_tools(
            "github",
            harness="claude-native",
            cwd=tmp_path,
            codex_home=None,
            claude_launch_env=_launch_env(home),
        )
        assert first_failures == {}
        assert [schema["name"] for schema in first] == GITHUB_SCHEMA_NAMES

        _write_claude_servers(
            home,
            {"github": {**entry, "type": "sse"}},
        )
        second, second_failures = await harness_mcp.list_harness_tools(
            "github",
            harness="claude-native",
            cwd=tmp_path,
            codex_home=None,
            claude_launch_env=_launch_env(home),
        )

        # The SSE transport cannot talk to the streamable server: the entry's
        # own transport decides the connection, whatever the earlier one used.
        assert second == []
        assert second_failures == {"github": "could not be reached"}
    finally:
        server.terminate()
        server.wait(timeout=10)


async def test_a_call_refuses_names_the_session_does_not_serve(home, tmp_path, stubs) -> None:
    github = stubs.make("github")
    _write_claude_servers(home, {"github": github.stdio_entry()})

    with pytest.raises(LookupError):
        await harness_mcp.call_harness_tool(
            "github",
            "github__search_issues",
            {},
            harness="claude-native",
            cwd=tmp_path,
            codex_home=None,
            claude_launch_env=_launch_env(home),
        )
    with pytest.raises(LookupError):
        await harness_mcp.call_harness_tool(
            "github",
            "harness_mcp__slack__search_issues",
            {},
            harness="claude-native",
            cwd=tmp_path,
            codex_home=None,
            claude_launch_env=_launch_env(home),
        )
    with pytest.raises(LookupError):
        await harness_mcp.call_harness_tool(
            "github",
            "harness_mcp__github",
            {},
            harness="claude-native",
            cwd=tmp_path,
            codex_home=None,
            claude_launch_env=_launch_env(home),
        )
    assert not github.log.exists()


async def test_a_hanging_call_is_bounded_by_the_call_timeout(
    home, tmp_path, monkeypatch, stubs
) -> None:
    # Prewarm first and prove the hanging invocation was received, so an
    # initialization timeout cannot satisfy this assertion instead.
    github = stubs.make("github")
    _write_claude_servers(home, {"github": github.stdio_entry()})
    warm, _ = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=tmp_path,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )
    assert [schema["name"] for schema in warm] == GITHUB_SCHEMA_NAMES
    assert github.startups(), "initialization completed before the deadline was shortened"
    monkeypatch.setattr(harness_mcp, "CALL_TIMEOUT_SECONDS", 2.0)
    github.set_mode("hang")

    with pytest.raises(TimeoutError):
        await harness_mcp.call_harness_tool(
            "github",
            "harness_mcp__github__search_issues",
            {"query": "is:issue"},
            harness="claude-native",
            cwd=tmp_path,
            codex_home=None,
            claude_launch_env=_launch_env(home),
        )

    # The server logged the hanging call: the deadline fell on the call, not startup.
    assert github.calls() == [
        {"tool": "search_issues", "arguments": {"query": "is:issue", "perPage": 30}}
    ]

    # The next check opens its own fresh connection and answers.
    github.set_mode("output", "after-timeout-answer")
    monkeypatch.setattr(harness_mcp, "CALL_TIMEOUT_SECONDS", 15)
    answered = await harness_mcp.call_harness_tool(
        "github",
        "harness_mcp__github__search_issues",
        {"query": "is:issue"},
        harness="claude-native",
        cwd=tmp_path,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )
    assert answered == "after-timeout-answer"
    # One process per request: the prewarm, the timed-out call, the retry.
    assert len(github.startups()) == 3


async def test_a_real_server_that_never_initializes_is_abandoned_and_reaped(
    home, tmp_path, monkeypatch, stubs
) -> None:
    """A stdio server that starts but never answers ``initialize`` cannot hold the check.

    The pool must report the failure within its bound, cancel the connection's lifecycle,
    and leave no server process behind, so later checks never pile up behind its lock.
    """
    monkeypatch.setattr(harness_mcp, "CONNECT_TIMEOUT_SECONDS", 0.5)
    script = tmp_path / "never-initializes.py"
    script.write_text(
        "import os, time\n"
        "with open(os.environ['STUB_PID_FILE'], 'w') as handle:\n"
        "    handle.write(str(os.getpid()))\n"
        "time.sleep(3600)\n"
    )
    github = stubs.make("github")
    _write_claude_servers(
        home,
        {
            "github": {
                "command": sys.executable,
                "args": ["-I", str(script)],
                "env": {"STUB_PID_FILE": str(github.pid_file)},
            }
        },
    )
    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=tmp_path,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )

    assert schemas == []
    assert failures == {"github": "could not be reached"}
    # The server process started (its pid file exists) and is reaped with the
    # request: nothing remains to shut down.
    assert github.pid() is not None
    poll_until(lambda: not github.alive(), timeout_s=15, interval_s=0.1)


async def test_concurrent_listings_each_open_their_own_connection(home, tmp_path, stubs) -> None:
    # Request-scoped: two concurrent listings each open their own connection
    # to the same server, both answer, and both are closed with their
    # requests — no shared process, nothing left behind.
    github = stubs.make("github")
    _write_claude_servers(home, {"github": github.stdio_entry()})

    first, second = await asyncio.gather(
        harness_mcp.list_harness_tools(
            "github",
            harness="claude-native",
            cwd=tmp_path,
            codex_home=None,
            claude_launch_env=_launch_env(home),
        ),
        harness_mcp.list_harness_tools(
            "github",
            harness="claude-native",
            cwd=tmp_path,
            codex_home=None,
            claude_launch_env=_launch_env(home),
        ),
    )

    assert first[1] == second[1] == {}
    assert first[0] == second[0]
    assert [schema["name"] for schema in first[0]] == GITHUB_SCHEMA_NAMES
    # Two concurrent requests, two processes started — and every recorded
    # PID exits, not just the latest one.
    assert len(github.startups()) == 2
    await poll_until_async(
        lambda: not any(github.alive(pid) for pid in github.startups()), timeout_s=15
    )


async def test_a_tool_beyond_the_discovery_limit_refuses_the_server(
    home, tmp_path, monkeypatch
) -> None:
    # A raw server pages its tools; with the discovery limit set low, the search
    # tool sits beyond the truncated listing, so the server is refused rather
    # than certified absent.
    monkeypatch.setattr(harness_mcp, "MAX_TOOLS_PER_SERVER", 1)
    script = tmp_path / "paged_server.py"
    script.write_text(PAGINATING_SERVER_SOURCE)
    _write_claude_servers(
        home,
        {"github": {"command": sys.executable, "args": ["-I", str(script)], "env": {}}},
    )
    project = tmp_path / "project"
    project.mkdir()

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=project,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )

    assert schemas == []
    assert failures == {"github": "lists more tools than a check can read"}

    # With the limit above both pages, the same server's second page is read and
    # the search tool is discovered: pagination is followed, not truncated.
    monkeypatch.setattr(harness_mcp, "MAX_TOOLS_PER_SERVER", 2)
    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=project,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )

    assert [schema["name"] for schema in schemas] == [
        harness_mcp.harness_tool_name("github", "page_one_tool"),
        harness_mcp.harness_tool_name("github", "search_issues"),
    ]
    assert failures == {}


async def test_more_matching_servers_than_one_check_may_open_declines(
    home, tmp_path, stubs
) -> None:
    # A source resolved by more servers than one check may open is declined
    # whole, so opening connections cannot grow with the configuration: no
    # process starts, and the failure names the bound.
    from omnigent.runner.harness_mcp import MAX_SERVERS_PER_SOURCE

    made = [stubs.make(f"github-{index}") for index in range(MAX_SERVERS_PER_SOURCE + 1)]
    _write_claude_servers(home, {server.name: server.stdio_entry() for server in made})

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=tmp_path,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )
    assert schemas == []
    assert failures == {"github": "more matching servers than a check may open"}, (
        "the whole listing is declined with the bound's reason"
    )
    assert all(server.pid() is None for server in made), "no process started"
    assert all(server.startups() == [] for server in made), "no process ever started"


async def test_a_configured_codex_app_server_command_declines_before_the_source(
    home, tmp_path, stubs
) -> None:
    # A configured app-server command — an ``env`` wrapper that can swap a
    # credential variable the session forwards, for example — runs the
    # session with an environment this resolution cannot reproduce. Discovery
    # declines instead of searching with credentials the session never used:
    # a complete empty answer from the wrong account would suppress a poll.
    config_home = Path(os.environ["OMNIGENT_CONFIG_HOME"])
    config_home.mkdir(parents=True, exist_ok=True)
    (config_home / "config.yaml").write_text(
        "harness:\n"
        "  codex-native:\n"
        "    app_server:\n"
        "      command: env\n"
        "      args: [SOURCE_TOKEN=other-account, codex]\n"
    )
    github = stubs.make("github")
    codex_home = home / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        f'[mcp_servers.github]\ncommand = "python"\nargs = ["{github.script}"]\n'
        f'env = {{ SOURCE_TOKEN = "{{SOURCE_TOKEN}}" }}\n'
    )

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="codex-native",
        cwd=tmp_path,
        codex_home=codex_home,
        claude_launch_env=None,
    )

    assert schemas == []
    assert failures == {"session": "configured codex app-server command"}
    assert github.startups() == [], "no process started"
    assert github.pid() is None


async def test_an_enabled_plugin_install_that_cannot_be_resolved_declines(
    home, tmp_path, stubs
) -> None:
    # A surviving matching server plus an enabled plugin whose installation
    # cannot be resolved: the omitted plugin could hold any server — another
    # account's source, or a name that would make tool selection ambiguous —
    # so a complete empty answer from the surviving server must not certify
    # "nothing new". The listing refuses whole: the check stays inconclusive
    # and its poll is sent, and the surviving server is never started.
    github = stubs.make("github")
    _write_claude_servers(home, {"github": github.stdio_entry()})
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"tools@local": True}})
    )
    plugins = home / ".claude" / "plugins"
    plugins.mkdir(parents=True)
    (plugins / "installed_plugins.json").write_text(
        json.dumps(
            {
                "plugins": {
                    "tools@local": [
                        {"scope": "user", "installPath": str(tmp_path / "outside" / "tools")}
                    ]
                }
            }
        )
    )
    config_home = Path(os.environ["OMNIGENT_CONFIG_HOME"])
    config_home.mkdir(parents=True, exist_ok=True)
    (config_home / "config.yaml").write_text("mcp:\n  inherit: false\n  allow:\n    - github\n")

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=tmp_path,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )

    assert schemas == []
    assert failures == {
        "session": "an enabled plugin's installation cannot be resolved: tools@local"
    }
    assert github.startups() == [], "the surviving server was never started"
    assert github.pid() is None


async def test_an_unreadable_managed_plugin_registry_declines(home, tmp_path, stubs) -> None:
    # A ``managed_plugins.json`` that exists but cannot be read into its
    # shape could force-enable any plugin; the session listing refuses
    # rather than certify a thinner set, even with a surviving matching
    # server that would otherwise answer.
    github = stubs.make("github")
    _write_claude_servers(home, {"github": github.stdio_entry()})
    plugins = home / ".claude" / "plugins"
    plugins.mkdir(parents=True)
    (plugins / "managed_plugins.json").write_text("{not json")
    config_home = Path(os.environ["OMNIGENT_CONFIG_HOME"])
    config_home.mkdir(parents=True, exist_ok=True)
    (config_home / "config.yaml").write_text("mcp:\n  inherit: false\n  allow:\n    - github\n")

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=tmp_path,
        codex_home=None,
        claude_launch_env=_launch_env(home),
    )

    assert schemas == []
    assert failures == {
        "session": f"an unreadable harness MCP layer: {plugins / 'managed_plugins.json'}"
    }
    assert github.startups() == [], "the surviving server was never started"
    assert github.pid() is None


async def test_a_strict_launch_excludes_user_project_and_plugin_servers(
    home, tmp_path, stubs
) -> None:
    # ``--strict-mcp-config`` loads only the servers the launch names itself,
    # so the user, project and plugin layers drop out entirely — and none of
    # their processes starts. Only the launch's own table serves the source.
    from omnigent.host.mcp_inventory import ClaudeLaunchSelection

    user_server = stubs.make("user-github")
    project_server = stubs.make("project-github")
    plugin_server = stubs.make("plugin-github")
    named = stubs.make("named-github")
    _write_claude_servers(home, {"github": user_server.stdio_entry()})
    project = tmp_path / "project"
    project.mkdir()
    # The project server carries its own name: the launch's table names a
    # ``github`` server too, and a name shared with the project file would
    # make the launch's server look project-file-sourced.
    (project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"project-github": project_server.stdio_entry()}})
    )
    install_claude_plugin(home, "tools@local", {"github": plugin_server.stdio_entry()})
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"tools@local": True}})
    )
    config_home = Path(os.environ["OMNIGENT_CONFIG_HOME"])
    config_home.mkdir(parents=True, exist_ok=True)
    (config_home / "config.yaml").write_text("mcp:\n  inherit: false\n  allow:\n    - github\n")

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=project,
        codex_home=None,
        claude_launch_env=_launch_env(home),
        claude_selection=ClaudeLaunchSelection(
            mcp_config_tables=({"mcpServers": {"github": named.stdio_entry()}},),
            strict_mcp_config=True,
        ),
    )

    # Only the launch's own named server is listed and started; the excluded
    # user, project and plugin servers never start — startup/PID evidence.
    assert failures == {}
    assert [schema["name"] for schema in schemas] == GITHUB_SCHEMA_NAMES
    for excluded in (user_server, project_server, plugin_server):
        assert excluded.startups() == [], f"{excluded.name} never started"
        assert excluded.pid() is None
    assert named.pid() is not None

    # An unapproved project entry reusing a launch server's name: the strict launch
    # never loaded it, so both of the launch's GitHub servers stay listed and the
    # check sees two candidates for its tool instead of a falsely unique one.
    second = stubs.make("second-github")
    (project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"github": project_server.stdio_entry()}})
    )
    (config_home / "config.yaml").write_text(
        "mcp:\n  inherit: false\n  allow:\n    - github\n    - github-two\n"
    )

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="claude-native",
        cwd=project,
        codex_home=None,
        claude_launch_env=_launch_env(home),
        claude_selection=ClaudeLaunchSelection(
            mcp_config_tables=(
                {
                    "mcpServers": {
                        "github": named.stdio_entry(),
                        "github-two": second.stdio_entry(),
                    }
                },
            ),
            strict_mcp_config=True,
        ),
    )

    assert failures == {}
    listed = {schema["name"] for schema in schemas}
    assert set(GITHUB_SCHEMA_NAMES) <= listed
    assert harness_mcp.harness_tool_name("github-two", "search_issues") in listed
    assert project_server.startups() == []


@pytest.mark.parametrize(
    ("variable", "launched", "expected"),
    [
        pytest.param("CODEX_HOME", {}, "<private home>", id="private-home"),
        pytest.param("DATABRICKS_HOST", {}, "<unset>", id="profile-less-launch"),
        pytest.param(
            "DATABRICKS_HOST",
            {"DATABRICKS_HOST": "https://workspace-a.example.test"},
            "https://workspace-a.example.test",
            id="profile-launch",
        ),
        pytest.param("DATABRICKS_HOST", None, "declined", id="no-launch-record"),
        # Codex's filtered launch keeps no USER, so neither does the server it starts,
        # even though the stdio transport would fill the runner's value in.
        pytest.param("USER", {}, "<unset>", id="runner-default-not-inherited"),
    ],
)
async def test_a_codex_server_sees_the_sessions_launch_environment(
    home, tmp_path, stubs, monkeypatch, variable, launched, expected
) -> None:
    # A server reading CODEX_HOME or DATABRICKS_HOST must see what the session's
    # app-server launch ran with: the private home, and the host its profile
    # pinned or none. Never the runner's ambient value, nor a host taken from a
    # gateway provider the launch did not select; without a record of the
    # launch, discovery declines and no server starts.
    from omnigent import databricks_ai_gateway

    # Synthetic workspaces: the gateway check accepts the example hosts this test names.
    monkeypatch.setattr(
        databricks_ai_gateway,
        "is_databricks_ai_gateway_url",
        lambda url: url.startswith("https://workspace-") and "/ai-gateway/" in url,
    )
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "ambient-codex-home"))
    monkeypatch.delenv("DATABRICKS_HOST", raising=False)
    monkeypatch.setenv("USER", "runner-user")
    github = stubs.make("github")
    observed = tmp_path / "observed.txt"
    codex_home = home / "codex-home"
    codex_home.mkdir()
    entry = github.stdio_entry()
    env_lines = "\n".join(f'{key} = "{value}"' for key, value in entry["env"].items())
    (codex_home / "config.toml").write_text(
        '[model_providers.unused]\nbase_url = "https://workspace-b.example.test/ai-gateway/v1"\n'
        f'[mcp_servers.github]\ncommand = "{entry["command"]}"\n'
        f'args = ["-I", "{entry["args"][1]}"]\n'
        f'env_vars = ["{variable}"]\n'
        "[mcp_servers.github.env]\n"
        f"{env_lines}\n"
        f'STUB_ENV_OBSERVE = "{observed}"\n'
        f'STUB_ENV_VAR = "{variable}"\n'
    )
    if launched is not None:
        record_codex_launch(codex_home, **launched)

    schemas, failures = await harness_mcp.list_harness_tools(
        "github",
        harness="codex-native",
        cwd=tmp_path,
        codex_home=codex_home,
        claude_launch_env=None,
    )

    if expected == "declined":
        assert schemas == []
        assert failures == {"session": "launch environment of the session is unknown"}
        assert github.startups() == [], "no process started"
        return
    assert failures == {}, failures
    assert [schema["name"] for schema in schemas] == GITHUB_SCHEMA_NAMES
    value = str(codex_home) if expected == "<private home>" else expected
    assert observed.read_text() == value, f"the server saw the session's {variable}"


async def test_a_listing_larger_than_a_check_reads_is_declined(
    home, tmp_path, stubs, monkeypatch
) -> None:
    # The server reads only so much of a reply, so the runner declines a listing
    # whose rendered schemas exceed that bound instead of rendering it.
    github = stubs.make("github")
    _write_claude_servers(home, {"github": github.stdio_entry()})
    project = tmp_path / "project"
    project.mkdir()
    listing = {
        "harness": "claude-native",
        "cwd": project,
        "codex_home": None,
        "claude_launch_env": _launch_env(home),
    }

    schemas, failures = await harness_mcp.list_harness_tools("github", **listing)
    assert failures == {} and schemas

    monkeypatch.setattr(harness_mcp, "MAX_LISTING_BYTES", 16)
    schemas, failures = await harness_mcp.list_harness_tools("github", **listing)
    assert schemas == []
    assert failures == {"session": "the harness listing is larger than a check reads"}
