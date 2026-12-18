"""Claude Code slash commands the claude-sdk composer offers for passthrough.

Import-safe: the harness registry declares these as a capability so the web
composer lists them; a typed command reaches the CLI as text.
"""

from __future__ import annotations

from omnigent.harness_capabilities import VendorSlashCommand

# Built-ins the SDK's CLI reports as supported (``get_server_info()["commands"]``)
# that no Omnigent built-in (/compact, /clear, /context, /goal, ...) already covers.
CLAUDE_SDK_PASSTHROUGH_COMMANDS: tuple[VendorSlashCommand, ...] = (
    VendorSlashCommand("init", "Initialize a new CLAUDE.md file with codebase documentation"),
    VendorSlashCommand("review", "Review a pull request"),
    VendorSlashCommand(
        "security-review",
        "Complete a security review of the pending changes on the current branch",
    ),
    VendorSlashCommand("usage", "Show the total cost and duration of the current session"),
    VendorSlashCommand("insights", "Generate a report analyzing your Claude Code sessions"),
)
