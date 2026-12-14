"""The host MCP inventory reports names and metadata, never secrets."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from omnigent.host import mcp_inventory
from omnigent.host.mcp_inventory import (
    HostMcpInventory,
    discover_mcp_servers,
    read_auth_status_overlay,
)
from omnigent.spec.skill_sources import _plugin_asset_id
from tests._helpers.claude_plugins import install_claude_plugin

_SECRET = "sk-live-secret-token"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.setattr(mcp_inventory, "_warned_auth_status", None)
    # A real managed config or status-file override on the dev machine must not leak in.
    monkeypatch.setattr(mcp_inventory, "_managed_mcp_paths", tuple)
    monkeypatch.delenv(mcp_inventory.MCP_AUTH_STATUS_ENV, raising=False)
    return home


def _write_managed_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, servers: dict[str, object]
) -> Path:
    """Point the managed chain at a writable copy of Claude Code's enterprise config."""
    path = tmp_path / "managed" / "managed-mcp.json"
    _write_json(path, {"mcpServers": servers})
    monkeypatch.setattr(mcp_inventory, "_managed_mcp_paths", lambda: (path,))
    return path


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def _stdio(**extra: object) -> dict[str, object]:
    return {
        "type": "stdio",
        "command": "/usr/bin/tool",
        "args": ["--token", _SECRET],
        "env": {"API_KEY": _SECRET},
        **extra,
    }


def _write_claude_plugin(config_dir: Path, *, enabled: bool = True) -> None:
    plugin = config_dir / "plugins" / "cache" / "market" / "figma" / "1.0"
    _write_json(plugin / ".mcp.json", {"mcpServers": {"figma": _stdio()}})
    _write_json(
        plugin / ".claude-plugin" / "plugin.json",
        {"name": "figma", "mcpServers": {"figma": _stdio(), "figjam": {"url": "https://f.io/m"}}},
    )
    _write_json(
        config_dir / "plugins" / "installed_plugins.json",
        {
            "version": 2,
            "plugins": {"figma@market": [{"scope": "user", "installPath": str(plugin)}]},
        },
    )
    _write_json(config_dir / "settings.json", {"enabledPlugins": {"figma@market": enabled}})


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory permissions")
def test_unreadable_plugin_install_path_skips_only_that_plugin(home: Path) -> None:
    """A plugin dir that can't be stat'ed must not drop the rest of the Claude inventory."""
    config = home / ".claude"
    cache = config / "plugins" / "cache" / "market"
    healthy = cache / "figma" / "1.0"
    _write_json(healthy / ".mcp.json", {"mcpServers": {"figma": _stdio()}})
    locked_parent = cache / "locked"
    locked = locked_parent / "tool" / "1.0"
    _write_json(locked / ".mcp.json", {"mcpServers": {"tool": _stdio()}})
    _write_json(home / ".claude.json", {"mcpServers": {"github": _stdio()}})
    _write_json(
        config / "plugins" / "installed_plugins.json",
        {
            "version": 2,
            "plugins": {
                "tool@market": [{"scope": "user", "installPath": str(locked)}],
                "figma@market": [{"scope": "user", "installPath": str(healthy)}],
            },
        },
    )
    _write_json(
        config / "settings.json",
        {"enabledPlugins": {"tool@market": True, "figma@market": True}},
    )

    locked_parent.chmod(0)
    try:
        servers = discover_mcp_servers()
    finally:
        locked_parent.chmod(0o755)

    assert [(s["name"], s.get("plugin")) for s in servers if s["harness"] == "claude"] == [
        ("github", None),
        ("figma", "figma"),
    ]


def test_reads_each_harness_and_drops_secrets(home: Path) -> None:
    _write_json(
        home / ".claude.json",
        {
            "mcpServers": {
                "github": _stdio(),
                "linear": {
                    "type": "http",
                    "url": f"https://mcp.linear.app/mcp?token={_SECRET}",
                    "headers": {"Authorization": f"Bearer {_SECRET}"},
                },
                "omnigent": _stdio(),
            },
            "projects": {"/repo": {"mcpServers": {"project-only": _stdio()}}},
        },
    )
    _write_claude_plugin(home / ".claude")
    (home / ".codex").mkdir()
    (home / ".codex" / "config.toml").write_text(
        "[mcp_servers.glean]\n"
        f'command = "glean"\nargs = ["{_SECRET}"]\nenv = {{ TOKEN = "{_SECRET}" }}\n'
        '[mcp_servers.off]\ncommand = "off"\nenabled = false\n'
        '[mcp_servers.docs]\nurl = "https://docs.example.com/mcp"\n'
        '[mcp_servers.omnigent]\ncommand = "python"\n'
    )
    _write_json(home / ".cursor" / "mcp.json", {"mcpServers": {"slack": _stdio()}})
    _write_json(
        home / ".pi" / "agent" / "mcp.json",
        {
            "mcpServers": {
                "jira": _stdio(),
                "wiki": {
                    "url": f"https://wiki.example.com/mcp?key={_SECRET}",
                    "headers": {"Authorization": f"Bearer {_SECRET}"},
                },
                # Pi reads a transport-less entry as an override of a server defined elsewhere.
                "github": {"exposure": "lazy"},
                "omnigent": _stdio(),
            }
        },
    )

    servers = discover_mcp_servers()

    assert servers == [
        {"name": "github", "harness": "claude", "transport": "stdio", "scope": "user"},
        {
            "name": "linear",
            "harness": "claude",
            "transport": "http",
            "scope": "user",
            "url_host": "mcp.linear.app",
        },
        {
            "name": "figma",
            "harness": "claude",
            "transport": "stdio",
            "scope": "user",
            "plugin": "figma",
            "source_id": _plugin_asset_id("figma@market", "mcp", "figma"),
        },
        {
            "name": "figjam",
            "harness": "claude",
            "transport": "http",
            "scope": "user",
            "plugin": "figma",
            "source_id": _plugin_asset_id("figma@market", "mcp", "figjam"),
            "url_host": "f.io",
        },
        {"name": "glean", "harness": "codex", "transport": "stdio", "scope": "user"},
        {
            "name": "docs",
            "harness": "codex",
            "transport": "http",
            "scope": "user",
            "url_host": "docs.example.com",
        },
        {"name": "slack", "harness": "cursor", "transport": "stdio", "scope": "user"},
        {"name": "jira", "harness": "pi", "transport": "stdio", "scope": "user"},
        {
            "name": "wiki",
            "harness": "pi",
            "transport": "http",
            "scope": "user",
            "url_host": "wiki.example.com",
        },
    ]
    assert _SECRET not in json.dumps(servers)
    assert "/usr/bin/tool" not in json.dumps(servers)


def test_honors_claude_and_codex_config_homes(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude_dir = tmp_path / "claude-config"
    codex_home = tmp_path / "codex-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _write_json(home / ".claude.json", {"mcpServers": {"wrong-home": _stdio()}})
    _write_json(claude_dir / ".claude.json", {"mcpServers": {"right-home": _stdio()}})
    _write_claude_plugin(claude_dir, enabled=False)
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('[mcp_servers.codex-home]\ncommand = "x"\n')

    assert [(s["harness"], s["name"]) for s in discover_mcp_servers()] == [
        ("claude", "right-home"),
        ("codex", "codex-home"),
    ]


def test_honors_pi_coding_agent_dir(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pi_dir = tmp_path / "pi-agent"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_dir))
    _write_json(home / ".pi" / "agent" / "mcp.json", {"mcpServers": {"wrong-dir": _stdio()}})
    _write_json(pi_dir / "mcp.json", {"mcpServers": {"right-dir": _stdio()}})

    assert [(s["harness"], s["name"]) for s in discover_mcp_servers()] == [("pi", "right-dir")]


def test_missing_and_malformed_configs_do_not_fail(
    home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert discover_mcp_servers() == []
    assert not caplog.records

    (home / ".claude.json").write_text("{not json")
    (home / ".codex").mkdir()
    (home / ".codex" / "config.toml").write_text("[mcp_servers\n")
    (home / ".pi" / "agent").mkdir(parents=True)
    (home / ".pi" / "agent" / "mcp.json").write_text("{not json")
    _write_json(
        home / ".cursor" / "mcp.json",
        {"mcpServers": {"ok": {"command": "x"}, "junk": "not a table", "bare": {}}},
    )

    assert discover_mcp_servers() == [
        {"name": "ok", "harness": "cursor", "transport": "stdio", "scope": "user"}
    ]
    assert {"claude", "codex", "pi"} <= {
        word for record in caplog.records for word in record.getMessage().split()
    }


def test_one_harness_crashing_keeps_the_others(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_json(home / ".cursor" / "mcp.json", {"mcpServers": {"slack": _stdio()}})

    def crash(*_args: object) -> list[dict[str, str]]:
        raise RuntimeError("boom")

    monkeypatch.setattr(mcp_inventory, "_claude_servers", crash)
    assert [s["name"] for s in discover_mcp_servers()] == ["slack"]


def test_inventory_caches_until_the_ttl(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(mcp_inventory.time, "monotonic", lambda: now[0])
    config = home / ".cursor" / "mcp.json"
    _write_json(config, {"mcpServers": {"first": _stdio()}})
    inventory = HostMcpInventory()
    assert [s["name"] for s in inventory.discover()] == ["first"]

    _write_json(config, {"mcpServers": {"second": _stdio()}})
    inventory.discover()[0]["name"] = "mutated"
    assert [s["name"] for s in inventory.discover()] == ["first"]

    now[0] += mcp_inventory.MCP_INVENTORY_CACHE_TTL_SECONDS + 1
    assert [s["name"] for s in inventory.discover()] == ["second"]


def _write_auth_status(home: Path, servers: list[object]) -> None:
    _write_json(home / ".omnigent" / "mcp-auth-status.json", {"servers": servers})


def test_auth_status_is_stamped_on_the_servers_it_names(home: Path) -> None:
    _write_json(
        home / ".cursor" / "mcp.json",
        {"mcpServers": {"slack": _stdio(), "linear": {"url": "https://mcp.linear.app/mcp"}}},
    )
    _write_auth_status(
        home,
        [
            {"harness": "cursor", "name": "slack", "status": "connected"},
            {
                "harness": "cursor",
                "name": "linear",
                "status": "sign_in_required",
                "sign_in_url": "https://auth.example.com/start?state=abc",
            },
            # A server the inventory did not find, and one on another harness, are ignored.
            {"harness": "cursor", "name": "ghost", "status": "connected"},
            {"harness": "claude", "name": "slack", "status": "sign_in_required"},
        ],
    )

    servers = HostMcpInventory().discover()

    assert [(s["name"], s.get("auth_status"), s.get("sign_in_url")) for s in servers] == [
        ("slack", "connected", None),
        ("linear", "sign_in_required", "https://auth.example.com/start?state=abc"),
    ]


@pytest.mark.parametrize(
    "entry",
    [
        {"harness": "cursor", "name": "slack", "status": "pending"},
        {"harness": "cursor", "name": "slack"},
        {"harness": "cursor", "name": 7, "status": "connected"},
        "slack",
    ],
)
def test_auth_status_entries_that_do_not_validate_are_dropped(home: Path, entry: object) -> None:
    _write_json(home / ".cursor" / "mcp.json", {"mcpServers": {"slack": _stdio()}})
    _write_auth_status(home, [entry])
    assert "auth_status" not in HostMcpInventory().discover()[0]


@pytest.mark.parametrize(
    "status,url,expected",
    [
        (
            "sign_in_required",
            "https://auth.example.com/go",
            {"sign_in_url": "https://auth.example.com/go"},
        ),
        (
            "sign_in_required",
            "http://auth.example.com/go",
            {"sign_in_url": "http://auth.example.com/go"},
        ),
        # Only a page a browser can open is passed on.
        ("sign_in_required", "javascript:alert(1)", {}),
        ("sign_in_required", "file:///etc/passwd", {}),
        ("sign_in_required", "auth.example.com", {}),
        ("sign_in_required", "//auth.example.com/go", {}),
        ("sign_in_required", "http://[::1", {}),  # urlsplit raises on this
        ("sign_in_required", "", {}),
        ("sign_in_required", 5, {}),
        # A connected account has nothing to sign in to.
        ("connected", "https://auth.example.com/go", {}),
    ],
)
def test_only_an_openable_url_is_reported_and_only_while_sign_in_is_due(
    home: Path, status: str, url: object, expected: dict[str, str]
) -> None:
    _write_auth_status(
        home, [{"harness": "cursor", "name": "slack", "status": status, "sign_in_url": url}]
    )
    assert read_auth_status_overlay(home) == {
        ("cursor", "slack"): {"auth_status": status, **expected}
    }


def test_an_oversized_status_file_is_ignored(home: Path) -> None:
    """The report is a short list; a huge file is not parsed on every poll."""
    path = home / ".omnigent" / "mcp-auth-status.json"
    path.parent.mkdir(parents=True)
    padding = "x" * mcp_inventory.MCP_AUTH_STATUS_MAX_BYTES
    path.write_text(
        json.dumps(
            {
                "pad": padding,
                "servers": [{"harness": "cursor", "name": "slack", "status": "connected"}],
            }
        )
    )
    assert path.stat().st_size > mcp_inventory.MCP_AUTH_STATUS_MAX_BYTES
    assert read_auth_status_overlay(home) == {}


def test_a_status_path_that_is_not_a_regular_file_is_ignored(home: Path) -> None:
    """A FIFO reports size 0 and would block this thread forever; the panel polls it."""
    path = home / ".omnigent" / "mcp-auth-status.json"
    path.parent.mkdir(parents=True)
    os.mkfifo(path)
    assert read_auth_status_overlay(home) == {}


def test_an_unusable_status_file_is_logged_once_per_change(
    home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The panel polls this file every few seconds; one bad write is one warning."""
    path = home / ".omnigent" / "mcp-auth-status.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    with caplog.at_level("WARNING", logger="omnigent.host.mcp_inventory"):
        for _ in range(3):
            assert read_auth_status_overlay(home) == {}
        assert len(caplog.records) == 1

        # A later bad write is a new problem and is reported again.
        path.write_text("{still not json either}")
        assert read_auth_status_overlay(home) == {}
        assert len(caplog.records) == 2

        # Once it parses, the next bad write is reported rather than suppressed.
        _write_auth_status(home, [])
        assert read_auth_status_overlay(home) == {}
        path.write_text("{broken again")
        assert read_auth_status_overlay(home) == {}
        assert len(caplog.records) == 3


def test_malformed_or_missing_auth_status_file_changes_nothing(home: Path) -> None:
    _write_json(home / ".cursor" / "mcp.json", {"mcpServers": {"slack": _stdio()}})
    assert "auth_status" not in HostMcpInventory().discover()[0]
    path = home / ".omnigent" / "mcp-auth-status.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    assert "auth_status" not in HostMcpInventory().discover()[0]
    _write_json(path, {"servers": {"slack": "connected"}})
    assert "auth_status" not in HostMcpInventory().discover()[0]
    # Deeply nested JSON raises RecursionError, which is not a ValueError: letting it
    # escape would lose every host server, not just the account state.
    path.write_text("[" * 60_000)
    servers = HostMcpInventory().discover()
    assert [s["name"] for s in servers] == ["slack"]
    assert "auth_status" not in servers[0]


def test_auth_status_is_fresh_while_the_config_scan_is_cached(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_inventory.time, "monotonic", lambda: 100.0)
    _write_json(home / ".cursor" / "mcp.json", {"mcpServers": {"slack": _stdio()}})
    inventory = HostMcpInventory()
    _write_auth_status(
        home,
        [
            {
                "harness": "cursor",
                "name": "slack",
                "status": "sign_in_required",
                "sign_in_url": "https://a.b/",
            }
        ],
    )
    assert inventory.discover()[0]["auth_status"] == "sign_in_required"

    # The sign-in manager flips the file; the next request sees it without a rescan.
    _write_auth_status(home, [{"harness": "cursor", "name": "slack", "status": "connected"}])
    first = inventory.discover()[0]
    assert (first["auth_status"], first.get("sign_in_url")) == ("connected", None)
    # And the cached scan itself is not mutated by the overlay.
    _write_auth_status(home, [])
    assert "auth_status" not in inventory.discover()[0]


def test_a_managed_config_lists_only_the_servers_claude_code_loads(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An organization's pinned servers are often the ones needing sign-in, so the
    inventory has to see them. While the file exists Claude Code loads no user, project
    or plugin server, so those rows would name servers no session can reach."""
    _write_claude_plugin(home / ".claude")
    _write_managed_mcp(
        tmp_path,
        monkeypatch,
        {
            "linear": {"type": "http", "url": f"https://mcp.linear.app/mcp?token={_SECRET}"},
            "github": _stdio(),
            "off": _stdio(enabled=False),
            # Omnigent's own relay is not user config wherever it appears.
            "omnigent": _stdio(),
        },
    )
    _write_json(
        home / ".claude.json",
        {
            "mcpServers": {
                "github": {"type": "http", "url": "https://user.example.com/mcp"},
                "own": _stdio(),
            }
        },
    )

    servers = discover_mcp_servers()

    assert servers == [
        {
            "name": "linear",
            "harness": "claude",
            "transport": "http",
            "scope": "user",
            "managed": "true",
            "url_host": "mcp.linear.app",
        },
        {
            "name": "github",
            "harness": "claude",
            "transport": "stdio",
            "scope": "user",
            "managed": "true",
        },
    ]
    assert _SECRET not in json.dumps(servers)

    # A file that can't be parsed or read still keeps exclusive control, so Claude Code
    # loads nothing.
    managed = tmp_path / "managed" / "managed-mcp.json"
    managed.write_text("not json")
    assert discover_mcp_servers() == []

    managed.write_text(json.dumps({"mcpServers": {"linear": _stdio()}}))
    from omnigent.spec import skill_sources

    read_config_text = skill_sources.read_config_text

    def deny_managed(path: Path, *args: object, **kwargs: object) -> str:
        if path == managed:
            raise PermissionError(13, "Permission denied", str(path))
        return read_config_text(path, *args, **kwargs)

    monkeypatch.setattr(skill_sources, "read_config_text", deny_managed)
    assert discover_mcp_servers() == []


def test_only_the_first_readable_managed_config_counts(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude Code reads the managed chain first-readable-wins, so a lower-precedence
    file is ignored even when the winning one pins no servers."""
    missing = tmp_path / "missing" / "managed-mcp.json"
    unreadable = tmp_path / "unreadable" / "managed-mcp.json"
    unreadable.parent.mkdir(parents=True)
    unreadable.write_text("not json")
    winner = tmp_path / "winner" / "managed-mcp.json"
    _write_json(winner, {"mcpServers": {"linear": _stdio()}})
    lower = tmp_path / "lower" / "managed-mcp.json"
    _write_json(lower, {"mcpServers": {"github": _stdio()}})
    paths = (missing, unreadable, winner, lower)
    monkeypatch.setattr(mcp_inventory, "_managed_mcp_paths", lambda: paths)

    assert [server["name"] for server in discover_mcp_servers()] == ["linear"]

    # A winning file with no servers still shadows the lower-precedence one.
    _write_json(winner, {"permissions": {}})
    assert discover_mcp_servers() == []


def test_without_a_managed_config_nothing_changes(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The common install has no such file; discovery must not depend on it."""
    _write_json(home / ".claude.json", {"mcpServers": {"own": _stdio()}})
    monkeypatch.setattr(
        mcp_inventory, "_managed_mcp_paths", lambda: (tmp_path / "absent" / "managed-mcp.json",)
    )
    assert discover_mcp_servers() == [
        {"name": "own", "harness": "claude", "transport": "stdio", "scope": "user"}
    ]


def test_a_managed_server_reaches_the_panel_with_its_account_state(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end for the case the feature exists for: a server the user cannot edit,
    reported as needing sign-in, arriving at the panel with its state and URL."""
    from omnigent.host.frames import (
        HostMcpServersResultFrame,
        decode_host_frame,
        encode_host_frame,
    )
    from omnigent.server.routes.mcp_servers import McpServerSummary

    _write_managed_mcp(tmp_path, monkeypatch, {"linear": {"url": "https://mcp.linear.app/mcp"}})
    _write_auth_status(
        home,
        [
            {
                "harness": "claude",
                "name": "linear",
                "status": "sign_in_required",
                "sign_in_url": "https://auth.example.com/start",
            }
        ],
    )

    discovered = HostMcpInventory().discover()
    answered = decode_host_frame(
        encode_host_frame(HostMcpServersResultFrame("r", "ok", mcp_servers=discovered))
    )
    assert isinstance(answered, HostMcpServersResultFrame)
    published = McpServerSummary.model_validate(answered.mcp_servers[0]).model_dump()

    assert published["name"] == "linear"
    assert published["managed"] is True
    assert published["auth_status"] == "sign_in_required"
    assert published["sign_in_url"] == "https://auth.example.com/start"


def test_the_status_file_can_live_outside_a_read_only_home(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where ``$HOME`` is read-only, producer and reader agree through the env var."""
    _write_json(home / ".cursor" / "mcp.json", {"mcpServers": {"slack": _stdio()}})
    elsewhere = tmp_path / "run" / "mcp-auth-status.json"
    _write_json(
        elsewhere, {"servers": [{"harness": "cursor", "name": "slack", "status": "connected"}]}
    )
    # The default location is deliberately left empty.
    assert HostMcpInventory().discover()[0].get("auth_status") is None

    monkeypatch.setenv(mcp_inventory.MCP_AUTH_STATUS_ENV, str(elsewhere))
    assert HostMcpInventory().discover()[0]["auth_status"] == "connected"


@pytest.mark.parametrize("harness", ["claude", "codex", "cursor"])
@pytest.mark.parametrize("managed", [False, True])
def test_enablement_overlay_refreshes_without_rescan(home, monkeypatch, harness, managed):
    from omnigent.mcp_disabled_servers import ServerKey, set_disabled

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(home / "omnigent-config"))
    if harness != "cursor":
        set_disabled(ServerKey(harness, "docs"), True)
    if harness == "claude":
        set_disabled(ServerKey(harness, "docs", "toolkit"), True)
    row = {"name": "docs", "harness": harness, "transport": "stdio", "scope": "user"}
    if managed:
        row["managed"] = "true"
    plugin_row = {**row, "plugin": "toolkit"}
    plugin_row.pop("managed", None)
    discovered = [row, *([plugin_row] if harness == "claude" else [])]
    monkeypatch.setattr(mcp_inventory, "discover_mcp_servers", lambda: discovered)
    inventory = HostMcpInventory()
    result, *plugin_results = inventory.discover()
    if harness == "cursor":
        assert "enabled" not in result and "locked" not in result
    else:
        assert result["enabled"] == str(managed).lower()
        assert result["locked"] == str(managed).lower()
        for plugin_result in plugin_results:
            assert plugin_result["locked"] == str(managed).lower()
            assert plugin_result["enabled"] == str(managed).lower()
    assert "enabled" not in row and "enabled" not in plugin_row
    discovered = [{**row, "name": "new"}]
    assert inventory.discover()[0]["name"] == "docs"
    if harness != "cursor":
        set_disabled(ServerKey(harness, "docs"), False)
        refreshed = inventory.discover()[0]
        assert refreshed["name"] == "docs"
        assert refreshed["enabled"] == "true"


def test_enablement_reads_one_snapshot_per_discovery(home, monkeypatch):
    from omnigent import mcp_disabled_servers

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(home / "omnigent-config"))
    key = mcp_disabled_servers.ServerKey("claude", "docs")
    mcp_disabled_servers.set_disabled(key, True)
    reads = []
    read = mcp_disabled_servers.read_disabled_servers

    def snapshot():
        reads.append(True)
        return read()

    monkeypatch.setattr(mcp_disabled_servers, "read_disabled_servers", snapshot)
    monkeypatch.setattr(
        mcp_inventory,
        "discover_mcp_servers",
        lambda: [
            {"name": name, "harness": "claude", "transport": "stdio", "scope": "user"}
            for name in ("docs", "other")
        ],
    )
    assert [row["enabled"] for row in HostMcpInventory().discover()] == ["false", "true"]
    assert reads == [True]


# The session layers: what one session's working directory adds for its own harness.


def test_a_claude_session_includes_its_project_mcp_json_layers(home, tmp_path) -> None:
    _write_json(
        home / ".claude.json",
        {"mcpServers": {"github": _stdio()}},
    )
    project = tmp_path / "project"
    _write_json(
        project / ".mcp.json",
        {"mcpServers": {"github": _stdio(), "jira": _stdio()}},
    )

    servers = mcp_inventory.session_configured_mcp_servers(
        "claude-native", project, claude_launch_env={"HOME": str(home)}
    )

    # Both layers stay visible, so a same-named server stays ambiguous to a caller
    # instead of hiding the project's instance behind the user's.
    assert [server.summary["name"] for server in servers] == ["github", "github", "jira"]


def test_a_claude_session_includes_its_per_project_user_config_entries(home, tmp_path) -> None:
    project = tmp_path / "project"
    _write_json(
        home / ".claude.json",
        {
            "mcpServers": {},
            "projects": {
                str(project): {"mcpServers": {"github": _stdio()}},
                "/somewhere/else": {"mcpServers": {"slack": _stdio()}},
            },
        },
    )

    servers = mcp_inventory.session_configured_mcp_servers(
        "claude-sdk", project, claude_launch_env={"HOME": str(home)}
    )

    assert [server.summary["name"] for server in servers] == ["github"]


def test_a_managed_config_keeps_exclusive_control_of_a_session_too(
    home, tmp_path, monkeypatch
) -> None:
    _write_json(home / ".claude.json", {"mcpServers": {"github": _stdio()}})
    project = tmp_path / "project"
    _write_json(project / ".mcp.json", {"mcpServers": {"jira": _stdio()}})
    _write_managed_mcp(tmp_path, monkeypatch, {"atlassian": _stdio()})

    servers = mcp_inventory.session_configured_mcp_servers(
        "claude-native", project, claude_launch_env={"HOME": str(home)}
    )

    assert [server.summary["name"] for server in servers] == ["atlassian"]


def test_sessions_of_other_harnesses_never_list_claude_servers(home, tmp_path) -> None:
    _write_json(home / ".claude.json", {"mcpServers": {"github": _stdio()}})
    _write_json(home / ".cursor" / "mcp.json", {"mcpServers": {"slack": _stdio()}})

    servers = mcp_inventory.session_configured_mcp_servers(
        "claude-native", tmp_path, claude_launch_env={"HOME": str(home)}
    )

    # A Claude session reads only Claude's configuration; Cursor's server, which sits
    # right beside it, never appears.
    assert [server.summary["name"] for server in servers] == ["github"]
    with pytest.raises(ValueError):
        mcp_inventory.session_configured_mcp_servers("openai-agents", tmp_path)


def test_a_claude_session_refuses_an_unreadable_project_layer(home, tmp_path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".mcp.json").write_text("{not json")

    with pytest.raises(ValueError, match="unreadable harness MCP layer"):
        mcp_inventory.session_configured_mcp_servers(
            "claude-native", project, claude_launch_env={"HOME": str(home)}
        )


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
async def test_a_project_layer_that_is_a_fifo_is_refused_without_blocking(home, tmp_path) -> None:
    # A FIFO with no writer would block a plain read forever and hold the worker
    # thread; the bounded reader opens it without waiting and refuses it as an
    # unreadable layer, so the listing declines promptly.
    project = tmp_path / "project"
    project.mkdir()
    os.mkfifo(project / ".mcp.json")

    with pytest.raises(ValueError, match="unreadable harness MCP layer"):
        await asyncio.wait_for(
            asyncio.to_thread(
                mcp_inventory.session_configured_mcp_servers,
                "claude-native",
                project,
                claude_launch_env={"HOME": str(home)},
            ),
            timeout=10,
        )


def test_the_config_reader_reads_only_bounded_regular_files(tmp_path) -> None:
    from omnigent.spec.skill_sources import read_config_text

    regular = tmp_path / "settings.json"
    regular.write_text('{"a": 1}')
    assert read_config_text(regular) == '{"a": 1}'
    with pytest.raises(OSError, match="larger than"):
        read_config_text(regular, max_bytes=4)
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "pipe.json"
        os.mkfifo(fifo)
        with pytest.raises(OSError, match="not a regular file"):
            read_config_text(fifo)
    with pytest.raises(FileNotFoundError):
        read_config_text(tmp_path / "absent.json")


def test_a_claude_session_applies_project_plugin_settings(home, tmp_path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    install_claude_plugin(home, "tools@local", {"github": _stdio()})
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"tools@local": True}})
    )

    listed = mcp_inventory.session_configured_mcp_servers(
        "claude-native", project, claude_launch_env={"HOME": str(home)}
    )
    assert [server.summary["name"] for server in listed] == ["github"]

    # The project tier overrides the user's enablement in both directions.
    (project / ".claude").mkdir()
    (project / ".claude" / "settings.local.json").write_text(
        json.dumps({"enabledPlugins": {"tools@local": False}})
    )
    listed = mcp_inventory.session_configured_mcp_servers(
        "claude-native", project, claude_launch_env={"HOME": str(home)}
    )
    assert [server.summary["name"] for server in listed] == []

    (project / ".claude" / "settings.local.json").unlink()
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"tools@local": False}})
    )
    (project / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"tools@local": True}})
    )
    listed = mcp_inventory.session_configured_mcp_servers(
        "claude-native", project, claude_launch_env={"HOME": str(home)}
    )
    assert [server.summary["name"] for server in listed] == ["github"]
