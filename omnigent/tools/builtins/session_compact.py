"""Tool for requesting compaction of the current session."""

from __future__ import annotations

from typing import Any

from omnigent.tools.base import Tool


class SysSessionCompactTool(Tool):
    """Schema-only tool that requests compaction of the calling session."""

    @classmethod
    def name(cls) -> str:
        """Return the tool name."""
        return "sys_session_compact"

    @classmethod
    def description(cls) -> str:
        """Return the LLM-facing description."""
        return (
            "Request context compaction for your own session. The request runs after "
            "your current turn finishes, using the harness's existing /compact support. "
            "Save any essential working state before calling, then finish your turn. "
            "A queued response means accepted, not completed. Repeated pending requests "
            "are combined. Call directly, not through sys_call_async. "
            "Other sessions cannot be targeted."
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
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                },
            },
        }
