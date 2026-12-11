"""Tools an agent uses to build and run spaces, small web apps beside its sessions.

All are schema-only: the runner sends them to the server's ``/v1/spaces``
routes as the session's owner (``omnigent/runner/space_tools.py``). They make
up the ``spaces`` tool group, which an agent has when the server enables the
``spaces`` feature, unless its spec sets ``tool_groups.spaces: false``.

Their descriptions stay short because every turn carries them; how to work as a
space session, build a page and use the SDK is in the ``space`` framework skill
(``omnigent/resources/skills/space/SKILL.md``), offered with these tools.
"""

from __future__ import annotations

from typing import Any

from omnigent.tools.base import Tool

# The most ledger entries or records one list call returns.
SPACE_LIST_PAGE_MAX = 200
# What ``sys_space_records`` does, and the frame bridge method each one calls.
SPACE_RECORD_OPS = {
    "get": "data.v1.get",
    "list": "data.v1.list",
    "create": "data.v1.create",
    "replace": "data.v1.replace",
    "delete": "data.v1.delete",
}

_ID = {"type": "string", "description": "The space's ID."}
_STRING: dict[str, Any] = {"type": "string"}
_OPERATION_ID = {
    "type": "string",
    "maxLength": 128,
    "description": "Stable ID for this change, reused on retry; defaults to one per call.",
}
_SKILL = " Load the space skill first and follow it."


def _schema(
    name: str, description: str, properties: dict[str, Any], required: list[str]
) -> dict[str, Any]:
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


def _space_tool(
    tool_name: str, text: str, properties: dict[str, Any], required: list[str]
) -> type[Tool]:
    """A schema-only tool class; the runner dispatches it."""

    class _SpaceTool(Tool):
        @classmethod
        def name(cls) -> str:
            return tool_name

        @classmethod
        def description(cls) -> str:
            return text

        def get_schema(self) -> dict[str, Any]:
            return _schema(tool_name, text, properties, required)

    _SpaceTool.__name__ = _SpaceTool.__qualname__ = (
        "".join(part.capitalize() for part in tool_name.split("_")) + "Tool"
    )
    _SpaceTool.__doc__ = f"``{tool_name}``. Runner-dispatched to ``/v1/spaces``."
    return _SpaceTool


SysSpaceDescribeTool = _space_tool(
    "sys_space_describe",
    "Read a space's guide, collection schemas, rules and declared actions (empty until it is "
    "published), without its HTML, and what to do next. Call it before working on a space.",
    {"space_id": _ID},
    ["space_id"],
)
SysSpaceCreateTool = _space_tool(
    "sys_space_create",
    "Create a private space, a small web app such as a board or a tracker, shown beside your "
    "session (omit session_id; null: not shown)." + _SKILL,
    {
        "name": {"type": "string", "minLength": 1, "maxLength": 120},
        "session_id": {"type": ["string", "null"]},
        "as_template": {"type": "boolean"},
    },
    ["name"],
)
SysSpaceListTool = _space_tool(
    "sys_space_list",
    "List a page of the spaces your user owns.",
    {
        "limit": {"type": "integer", "minimum": 1, "maximum": SPACE_LIST_PAGE_MAX},
        "cursor": _STRING,
    },
    [],
)
SysSpaceGetTool = _space_tool(
    "sys_space_get",
    "Read a space's name, owner, published revision, version and your permissions.",
    {"space_id": _ID},
    ["space_id"],
)
SysSpaceRenameTool = _space_tool(
    "sys_space_rename",
    "Rename a space for everyone.",
    {"space_id": _ID, "name": {"type": "string", "minLength": 1, "maxLength": 120}},
    ["space_id", "name"],
)
SysSpaceActionListTool = _space_tool(
    "sys_space_action_list",
    "Read a page of a space's action ledger: each requested action's params, state, summary, "
    "version, and whether you requested it (`yours`).",
    {
        "space_id": _ID,
        "limit": {"type": "integer", "minimum": 1, "maximum": SPACE_LIST_PAGE_MAX},
        "cursor": _STRING,
    },
    ["space_id"],
)
SysSpaceActionUpdateTool = _space_tool(
    "sys_space_action_update",
    "Record an action's state, Markdown summary or working session; returns its new version."
    + _SKILL,
    {
        "space_id": _ID,
        "id": _STRING,
        "if_version": _STRING,
        "operation_id": _OPERATION_ID,
        "state": {"type": "string", "enum": ["queued", "running", "done", "failed", "cancelled"]},
        "summary": {"type": ["string", "null"], "maxLength": 4000},
        "session_id": {"type": ["string", "null"]},
    },
    ["space_id", "id", "if_version"],
)
SysSpaceCommentListTool = _space_tool(
    "sys_space_comment_list",
    "Read a page of the comments on parts of a space's page, each with the commented text "
    "(anchor) and status; follow `next_cursor` until null, pages can be short.",
    {
        "space_id": _ID,
        "status": {"type": "string", "enum": ["draft", "addressed"]},
        "limit": {"type": "integer", "minimum": 1, "maximum": SPACE_LIST_PAGE_MAX},
        "cursor": _STRING,
    },
    ["space_id"],
)
SysSpaceCommentUpdateTool = _space_tool(
    "sys_space_comment_update",
    "Mark a space comment addressed, or draft again.",
    {
        "space_id": _ID,
        "id": _STRING,
        "status": {"type": "string", "enum": ["draft", "addressed"]},
    },
    ["space_id", "id", "status"],
)
SysSpaceRevisionGetTool = _space_tool(
    "sys_space_revision_get",
    "Read a revision's HTML and configuration; omit revision_id for the published one.",
    {"space_id": _ID, "revision_id": _STRING},
    ["space_id"],
)
SysSpaceRevisionCreateTool = _space_tool(
    "sys_space_revision_create",
    "Upload an immutable space revision: one self-contained HTML page on the space SDK, "
    "with collections (JSON Schemas), rules, actions and an agent guide. To change one, "
    "give base_revision_id and edits instead of html; the rest is carried over." + _SKILL,
    {
        "space_id": _ID,
        "base_revision_id": _STRING,
        "edits": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "old": _STRING,
                    "start": _STRING,
                    "end": _STRING,
                    "new": _STRING,
                },
                "required": ["new"],
            },
            "description": "Exact replacements in order: old (once) with new, or the text "
            "between start and end markers (each once) with new.",
        },
        "html": _STRING,
        "sdk_version": {"type": "integer", "enum": [1]},
        "capabilities": {
            "type": "array",
            "items": {
                "type": "string",
                "enum": ["data.read", "data.write", "sessions.read", "tickets.read"],
            },
        },
        "collections": {"type": "object"},
        # Values "shared" or "viewer"; the skill explains them and the server checks them.
        "collection_scopes": {"type": "object"},
        "collection_defaults": {"type": "object"},
        "guide": _STRING,
        "constraints": {"type": "array", "items": {"type": "object"}},
        "actions": {"type": "array", "items": {"type": "object"}},
        # {name, prompt, schedule?}; the skill explains it and the server checks it.
        "automation": {"type": "object"},
    },
    ["space_id"],
)
SysSpacePublishTool = _space_tool(
    "sys_space_publish",
    "Publish an uploaded revision, keeping the records; if_version is the space's current "
    "version (null the first time)." + _SKILL,
    {"space_id": _ID, "revision_id": _STRING, "if_version": {"type": ["string", "null"]}},
    ["space_id", "revision_id", "if_version"],
)
SysSpaceRecordsTool = _space_tool(
    "sys_space_records",
    "Read or change a published space's records in one collection. op get (id): {record}, "
    "null if missing; list (limit, cursor): {items, next_cursor}; create (value, optional id); "
    "replace (id, value, if_version); delete (id, if_version)." + _SKILL,
    {
        "space_id": _ID,
        "op": {"type": "string", "enum": list(SPACE_RECORD_OPS)},
        "collection": _STRING,
        "id": _STRING,
        "value": {},
        "if_version": _STRING,
        "limit": {"type": "integer", "minimum": 1, "maximum": SPACE_LIST_PAGE_MAX},
        "cursor": _STRING,
        "operation_id": _OPERATION_ID,
    },
    ["space_id", "op", "collection"],
)

SPACE_TOOLS: tuple[type[Tool], ...] = (
    SysSpaceDescribeTool,
    SysSpaceCreateTool,
    SysSpaceListTool,
    SysSpaceGetTool,
    SysSpaceRenameTool,
    SysSpaceActionListTool,
    SysSpaceActionUpdateTool,
    SysSpaceCommentListTool,
    SysSpaceCommentUpdateTool,
    SysSpaceRevisionGetTool,
    SysSpaceRevisionCreateTool,
    SysSpacePublishTool,
    SysSpaceRecordsTool,
)
SPACE_TOOL_NAMES: frozenset[str] = frozenset(tool.name() for tool in SPACE_TOOLS)
