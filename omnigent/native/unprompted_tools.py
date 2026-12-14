"""Omnigent tools that native Claude Code and Codex sessions run without a default prompt.

A workflow's journal, its timers and the session's reminders are called by unattended
wakes with no one watching, so a default approval prompt would stall them. Explicit
ask and deny rules configured for these tools still apply.
"""

#: Names as the Omnigent MCP relay serves them; Claude Code prefixes ``mcp__omnigent__``.
UNPROMPTED_OMNIGENT_TOOLS: tuple[str, ...] = (
    "sys_journal_read",
    "sys_journal_write_plan",
    "sys_journal_write_status",
    "sys_journal_write_note",
    "sys_timer_set",
    "sys_timer_cancel",
    "sys_reminder_set",
)
