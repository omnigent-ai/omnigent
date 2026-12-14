"""The Omnigent tools native sessions run without a default prompt."""

from __future__ import annotations

from omnigent.native.unprompted_tools import UNPROMPTED_OMNIGENT_TOOLS
from omnigent.spec.types import AgentSpec
from omnigent.tools.manager import ToolManager


def test_every_registered_journal_timer_and_reminder_tool_runs_unprompted() -> None:
    """A new tool in these families is covered, and no tool outside them is."""
    registered = ToolManager(AgentSpec(spec_version=1)).get_tool_names()
    families = ("sys_journal_", "sys_timer_", "sys_reminder_")
    assert {name for name in registered if name.startswith(families)} == set(
        UNPROMPTED_OMNIGENT_TOOLS
    )
    assert len(UNPROMPTED_OMNIGENT_TOOLS) == len(set(UNPROMPTED_OMNIGENT_TOOLS))
