"""Omnigent tools that native Claude Code and Codex sessions run without a default prompt.

Unattended wakes and routine self-management call these with nobody watching, so a
default approval prompt would stall them. Each one reads, or changes only the session's
own work, the user's own listings or the user's own Inbox. Explicit ask and deny rules
for them still apply, and Omnigent policies still review the risky calls: see
:data:`omnigent.policies.builtins.safety.NATIVE_GUARDED_TOOLS`.
"""

#: Names as the Omnigent MCP relay serves them; Claude Code prefixes ``mcp__omnigent__``.
UNPROMPTED_OMNIGENT_TOOLS: tuple[str, ...] = (
    # A workflow's journal, its timers and the session's reminders.
    "sys_journal_read",
    "sys_journal_write_plan",
    "sys_journal_write_status",
    "sys_journal_write_note",
    "sys_timer_set",
    "sys_timer_cancel",
    "sys_reminder_set",
    # Saved workflows (a save never replaces one), and a workflow's questions to the user.
    "sys_workflow_list",
    "sys_workflow_load",
    "sys_workflow_save",
    "sys_workflow_request_input",
    # Reads, which the server bounds to what the session's user may see.
    "sys_read_inbox",
    "sys_session_list",
    "sys_session_get_info",
    "sys_session_get_history",
    "sys_scheduled_task_list",
    "sys_list_models",
    "sys_advise_models",
    "sys_agent_list",
    "sys_agent_get",
    "sys_policy_registry",
    "sys_terminal_list",
    "sys_terminal_read",
    "sys_files_list",
    "sys_files_download",
    "sys_user_inbox_list",
    "load_skill",
    "read_skill_file",
    "list_comments",
    "sys_space_list",
    "sys_space_get",
    "sys_space_describe",
    "sys_space_action_list",
    "sys_space_comment_list",
    "sys_space_revision_get",
    # Changes to the session's own work and the user's own listings and Inbox.
    "sys_session_rename",
    "sys_session_update",
    "sys_session_link_pr",
    "sys_project_update",
    "sys_scheduled_task_delete",
    "sys_trigger_subscription_update",
    "sys_cancel_task",
    "sys_cancel_async",
    "sys_user_inbox_post",
    "update_comment",
    "ui_open_file",
)
"""The Omnigent tools native sessions run without a default prompt."""

#: Run without a default prompt in Claude Code only through its memory hook, which checks
#: that the name is the session's own memory tool rather than another tool's.
UNPROMPTED_MEMORY_TOOLS: frozenset[str] = frozenset({"memory_get", "memory_list", "memory_write"})
