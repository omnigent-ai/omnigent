"""Agent tools that render and close A2UI surfaces in the session transcript.

Schema-only: the runner posts each call to the session's ``/a2ui`` routes (see
:mod:`omnigent_a2ui.runner`). They register with the opt-in ``a2ui`` tool
group, and the runner drops them unless the server turns on its ``a2ui`` feature.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from omnigent.tools.base import Tool
from omnigent_a2ui.protocol import CATALOG_ID, WAIT_HARD_CAP_S

_MAX_WAIT_SECONDS = int(WAIT_HARD_CAP_S)


class A2uiRenderArguments(BaseModel):
    """Arguments of ``sys_a2ui_render``."""

    model_config = ConfigDict(extra="forbid")

    messages: list[dict[str, Any]] = Field(min_length=1)
    wait: bool = False
    wait_seconds: float = Field(default=WAIT_HARD_CAP_S, ge=1, le=WAIT_HARD_CAP_S)


class A2uiDeleteArguments(BaseModel):
    """Arguments of ``sys_a2ui_delete``."""

    model_config = ConfigDict(extra="forbid")

    surface_id: str = Field(min_length=1)


class SysA2uiRenderTool(Tool):
    """Schema-only tool; the runner posts the batch to ``/a2ui/render``."""

    @classmethod
    def name(cls) -> str:
        """Return the tool name."""
        return "sys_a2ui_render"

    @classmethod
    def description(cls) -> str:
        """Return the agent-facing contract."""
        return (
            "Render or update interactive A2UI v1.0 surfaces in the chat using catalog "
            f"{CATALOG_ID}. Load the `a2ui` skill first. User actions arrive as a tool "
            "result (wait=true) or later as a message. Never collect secrets."
        )

    def get_schema(self) -> dict[str, Any]:
        """Return the OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "messages": {
                            "type": "array",
                            "items": {"type": "object"},
                            "minItems": 1,
                            "description": "A2UI v1.0 createSurface, updateComponents and "
                            "updateDataModel messages, applied in order.",
                        },
                        "wait": {
                            "type": "boolean",
                            "default": False,
                            "description": "Block up to `wait_seconds` for the user's first "
                            "action. Use only for one-shot forms that have a visible Button.",
                        },
                        "wait_seconds": {
                            "type": "number",
                            "minimum": 1,
                            "maximum": _MAX_WAIT_SECONDS,
                            "default": _MAX_WAIT_SECONDS,
                            "description": "Longest wait for the first action, in seconds.",
                        },
                    },
                    "required": ["messages"],
                    "additionalProperties": False,
                },
            },
        }


class SysA2uiDeleteTool(Tool):
    """Schema-only tool; the runner posts the request to ``/a2ui/surfaces/close``."""

    @classmethod
    def name(cls) -> str:
        """Return the tool name."""
        return "sys_a2ui_delete"

    @classmethod
    def description(cls) -> str:
        """Return the agent-facing contract."""
        return (
            "Close a live A2UI surface rendered with sys_a2ui_render. It stays in the chat, "
            "read-only, and stops accepting actions."
        )

    def get_schema(self) -> dict[str, Any]:
        """Return the OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "surface_id": {
                            "type": "string",
                            "minLength": 1,
                            "description": "The surfaceId the surface was created with.",
                        },
                    },
                    "required": ["surface_id"],
                    "additionalProperties": False,
                },
            },
        }


A2UI_TOOLS: tuple[type[Tool], ...] = (SysA2uiRenderTool, SysA2uiDeleteTool)
A2UI_TOOL_NAMES: frozenset[str] = frozenset(tool.name() for tool in A2UI_TOOLS)
