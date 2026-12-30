"""The Omnigent tools native sessions run without a default prompt."""

from __future__ import annotations

from omnigent.native.unprompted_tools import (
    POLICY_REVIEWED_AUTOMATION_TOOLS,
    UNPROMPTED_MEMORY_TOOLS,
    UNPROMPTED_OMNIGENT_TOOLS,
)
from omnigent.policies.builtins.safety import SCHEDULED_TASK_APPROVAL_TOOLS
from omnigent.spec.types import AgentSpec, ToolGroupsConfig
from omnigent.tools.builtins.advise_models import SysAdviseModelsTool
from omnigent.tools.builtins.journal import JOURNAL_TOOLS
from omnigent.tools.builtins.sys_terminal import SysTerminalListTool, SysTerminalReadTool
from omnigent.tools.builtins.watch import SysWatchPullRequestTool
from omnigent.tools.manager import ToolManager


def test_every_registered_journal_timer_and_reminder_tool_runs_unprompted() -> None:
    """A new tool in these families is covered, since unattended wakes call them."""
    registered = ToolManager(AgentSpec(spec_version=1)).get_tool_names()
    families = ("sys_journal_", "sys_timer_", "sys_reminder_")
    family = {name for name in registered if name.startswith(families)}
    assert family | {tool.name() for tool in JOURNAL_TOOLS} <= set(UNPROMPTED_OMNIGENT_TOOLS)


def test_each_unprompted_tool_is_a_registered_omnigent_tool_named_once() -> None:
    """A renamed or removed tool can't leave a stale approval behind."""
    spec = AgentSpec(spec_version=1, spawn=True, tool_groups=ToolGroupsConfig(files=True))
    # Registered only when the server can route, with the session's terminals, or while the
    # server's pull_request_watch flag is on.
    conditional = (
        SysAdviseModelsTool,
        SysTerminalListTool,
        SysTerminalReadTool,
        SysWatchPullRequestTool,
    )
    registered = set(ToolManager(spec).get_tool_names()) | {tool.name() for tool in conditional}
    assert set(UNPROMPTED_OMNIGENT_TOOLS) <= registered
    assert registered >= UNPROMPTED_MEMORY_TOOLS
    assert len(UNPROMPTED_OMNIGENT_TOOLS) == len(set(UNPROMPTED_OMNIGENT_TOOLS))


def test_reviewed_and_memory_tools_stay_off_the_exact_name_list() -> None:
    """Reviewed changes keep Omnigent's review; memory tools go through Claude's hook."""
    unprompted = set(UNPROMPTED_OMNIGENT_TOOLS)
    assert set(POLICY_REVIEWED_AUTOMATION_TOOLS) <= SCHEDULED_TASK_APPROVAL_TOOLS
    # A reminder only continues its own session; creates and updates keep the review.
    assert not (SCHEDULED_TASK_APPROVAL_TOOLS - {"sys_reminder_set"}) & unprompted
    # Delete keeps the harness prompt; no unconditional allow rule.
    assert not {"sys_scheduled_task_delete", "sys_session_update"} & unprompted
    # The memory hook checks the name is the session's own memory tool.
    assert not UNPROMPTED_MEMORY_TOOLS & unprompted
