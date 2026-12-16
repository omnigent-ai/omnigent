"""Install caller-named Claude plugins that declare MCP servers, under an isolated home."""

from __future__ import annotations

import json
from pathlib import Path


def install_claude_plugin(home: Path, key: str, servers: dict[str, object]) -> Path:
    """Install one plugin whose manifest declares *servers*; return its install path.

    ``key`` is the plugin's ``name@marketplace`` key, e.g. ``"tools@local"``.
    """
    name = key.split("@", 1)[0]
    install = home / ".claude" / "plugins" / name
    (install / ".claude-plugin").mkdir(parents=True)
    (install / ".claude-plugin" / "plugin.json").write_text(json.dumps({"mcpServers": servers}))
    plugins = home / ".claude" / "plugins"
    (plugins / "installed_plugins.json").write_text(
        json.dumps({"plugins": {key: [{"scope": "user", "installPath": str(install)}]}})
    )
    return install
