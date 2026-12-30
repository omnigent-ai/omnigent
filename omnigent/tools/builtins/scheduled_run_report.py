"""Tool for a scheduled run's agent to report the run as blocked or failed."""

from __future__ import annotations

from typing import Any

from omnigent.entities.scheduled_task import AGENT_REPORTED_REASON_MAX_CHARS
from omnigent.tools.base import Tool


class SysScheduledRunReportTool(Tool):
    """Schema-only tool that reports the current scheduled run's outcome."""

    @classmethod
    def name(cls) -> str:
        """Return the tool name."""
        return "sys_scheduled_run_report"

    @classmethod
    def description(cls) -> str:
        """Return the LLM-facing description."""
        return (
            "Use only during a scheduled automation run, when the run could not do its "
            "job: report it as blocked (waiting on something outside your control, such "
            "as access or a missing input) or failed. When the turn ends, the run is "
            "saved as failed with your one-line reason, so the owner sees it in the "
            "Automations inbox. The last report in the run wins. Outside a scheduled "
            "run it records nothing (returns no_running_run). Reports aren't supported "
            "for a run that continues an existing session, because that run ends when "
            "its prompt is delivered (returns continued_session_not_supported)."
        )

    def get_schema(self) -> dict[str, Any]:
        """Return the OpenAI-format schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "outcome": {"type": "string", "enum": ["blocked", "failed"]},
                        "reason": {
                            "type": "string",
                            "description": (
                                "One line the owner can act on, for example "
                                "'No read access to the team's tracker'."
                            ),
                            "minLength": 1,
                            "maxLength": AGENT_REPORTED_REASON_MAX_CHARS,
                        },
                    },
                    "required": ["outcome", "reason"],
                    "additionalProperties": False,
                },
            },
        }
