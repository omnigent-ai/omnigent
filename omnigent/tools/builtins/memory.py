"""Built-in long-term memory tools.

Memory persists across sessions, harnesses, models and forks, and belongs to the
signed-in user. These tools are schema-only: the runner dispatches each to the
Omnigent server's ``/v1/memory`` routes (same posture as the scheduled-task and
policy tools), where the server decides whose memory it is. The model never
supplies an owner.

* ``memory_search`` — find relevant memories, on backends that can search.
* ``memory_get`` — read one memory by path.
* ``memory_list`` — list memory paths and summaries.
* ``memory_write`` — save or replace a memory.
* ``memory_delete`` — remove a memory.
"""

from __future__ import annotations

from typing import Any

from omnigent.stores.memory_store import MAX_DESCRIPTION_LENGTH, MAX_SEARCH_LIMIT
from omnigent.tools.base import Tool

_PATH_DESCRIPTION = (
    "Absolute path, e.g. '/feedback/testing' or '/projects/<repo>/gotchas'. "
    "Group related memories under a shared prefix."
)
_PREFIX_DESCRIPTION = (
    "Only paths at or under this prefix, matched on whole path segments, "
    "e.g. '/projects/api'. Omit for all memories."
)
_SCOPE_DESCRIPTION = (
    "Omit for the user's own memory. In a Factory role's session, 'project' is the "
    "project's shared memory, which the Lead writes and every role reads; 'agent' is "
    "memory kept with the role's own agent, shared by each project that runs that agent."
)


def _scope_property() -> dict[str, Any]:
    """The optional ``scope`` argument, as a fresh schema object for each tool."""
    return {"type": "string", "enum": ["agent", "project"], "description": _SCOPE_DESCRIPTION}


def _schema(name: str, description: str, properties: dict[str, Any], required: list[str]):
    """Build an OpenAI-format function schema with no extra properties."""
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


class MemorySearchTool(Tool):
    """Search the user's memories. Runner-dispatched to ``POST /v1/memory/search``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"memory_search"``."""
        return "memory_search"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Find notes from earlier sessions when the answer depends on a user "
            "preference, past decision, or prior work. For example, search by project "
            "and topic when the user asks where they left off. If you already know "
            "the path, use memory_get."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return _schema(
            self.name(),
            self.description(),
            {
                "query": {"type": "string", "description": "Keywords to look for."},
                "path_prefix": {"type": "string", "description": _PREFIX_DESCRIPTION},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_SEARCH_LIMIT,
                    "description": "Maximum results (default 10).",
                },
                "scope": _scope_property(),
            },
            ["query"],
        )


class MemoryGetTool(Tool):
    """Read one memory. Runner-dispatched to ``GET /v1/memory/entry``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"memory_get"``."""
        return "memory_get"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Read a saved note by path when its index description matches the task. "
            "Use its details to recall a preference, resume earlier work, or check "
            "what the user previously decided."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return _schema(
            self.name(),
            self.description(),
            {
                "path": {"type": "string", "description": _PATH_DESCRIPTION},
                "scope": _scope_property(),
            },
            ["path"],
        )


class MemoryListTool(Tool):
    """List memory paths. Runner-dispatched to ``GET /v1/memory/entries``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"memory_list"``."""
        return "memory_list"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Browse saved paths and summaries when you need prior context for a user "
            "or project. Use memory_get to read a matching note. Pass next_page_token "
            "back as page_token to read the next page."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return _schema(
            self.name(),
            self.description(),
            {
                "path_prefix": {"type": "string", "description": _PREFIX_DESCRIPTION},
                "page_token": {
                    "type": "string",
                    "description": "next_page_token from the previous memory_list result.",
                },
                "scope": _scope_property(),
            },
            [],
        )


class MemoryWriteTool(Tool):
    """Save a memory. Runner-dispatched to ``PUT /v1/memory/entry``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"memory_write"``."""
        return "memory_write"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Save a preference, correction, or durable project decision for future "
            "sessions. Use this when the user asks you to remember something or "
            "corrects an earlier note. Writing to an existing path replaces it, so "
            "read it first and preserve details that still apply. Do not save secrets, "
            "credentials or one-off task details."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return _schema(
            self.name(),
            self.description(),
            {
                "path": {"type": "string", "description": _PATH_DESCRIPTION},
                "content": {"type": "string", "description": "The memory, as markdown."},
                "description": {
                    "type": "string",
                    "maxLength": MAX_DESCRIPTION_LENGTH,
                    "description": "One-line summary returned by memory_list and memory_search.",
                },
                "scope": _scope_property(),
            },
            ["path", "content"],
        )


class MemoryDeleteTool(Tool):
    """Delete a memory. Runner-dispatched to ``DELETE /v1/memory/entry``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"memory_delete"``."""
        return "memory_delete"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Remove a saved note when the user asks you to forget it or the whole "
            "note is obsolete. Use memory_write if only part of the note changed."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return _schema(
            self.name(),
            self.description(),
            {
                "path": {"type": "string", "description": _PATH_DESCRIPTION},
                "scope": _scope_property(),
            },
            ["path"],
        )
