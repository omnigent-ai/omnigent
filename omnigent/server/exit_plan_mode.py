"""Plan-review card helpers for Claude's ExitPlanMode tool.

Shared by the claude-native PermissionRequest route and the claude-sdk
elicitation bridge (``runtime/harnesses/_executor_adapter.py``) so both
harnesses show the same plan card and read its verdict the same way.

Kept dependency-free (stdlib/typing only) so runtime code can import it
without pulling in server-route modules.
"""

from __future__ import annotations

from typing import Any, Literal

ENTER_PLAN_MODE_TOOL = "EnterPlanMode"
EXIT_PLAN_MODE_TOOL = "ExitPlanMode"


def exit_plan_mode_extra(tool_input: Any) -> dict[str, Any] | None:
    """Return the ``exit_plan_mode`` elicitation extra for a gated ExitPlanMode call.

    The whole input rides through unfiltered: ``content_preview`` is truncated
    and the input's shape varies across Claude Code builds (``plan`` markdown,
    ``allowedPrompts``, ...).

    :param tool_input: The ExitPlanMode tool input, e.g. ``{"plan": "# Plan"}``.
    :returns: The input itself, or ``None`` when it is empty or not an object,
        leaving the binary approval card.
    """
    if isinstance(tool_input, dict) and tool_input:
        return tool_input
    return None


def plan_approval_mode(content: Any) -> Literal["auto", "default"]:
    """Permission mode an accepted plan card asks the session to switch into.

    "Yes, and use auto mode" sends ``allow_all_edits``; "Yes, manually approve
    edits" sends nothing and pins the prompting ``default`` mode.

    :param content: The accepted elicitation's ``content``, e.g.
        ``{"allow_all_edits": True}`` or ``None``.
    :returns: ``"auto"`` or ``"default"``.
    """
    if isinstance(content, dict) and content.get("allow_all_edits") is True:
        return "auto"
    return "default"


def rejection_feedback(content: Any) -> str | None:
    """Feedback typed into a declined card ("Reject with feedback"), if any.

    :param content: The declined elicitation's ``content``, e.g.
        ``{"feedback": "Split step 2"}``.
    :returns: The feedback text, or ``None`` when none was typed.
    """
    if not isinstance(content, dict):
        return None
    feedback = content.get("feedback")
    if isinstance(feedback, str) and feedback.strip():
        return feedback
    return None
