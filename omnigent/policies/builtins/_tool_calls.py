"""Reading MCP tool calls and their results in policy callables.

Shared by the policies that gate one service's tools (Google, Slack): strip the
server prefix from a tool name, read a call's arguments, parse a result, and
build the responses they return.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass
from typing import Any

from omnigent.policies.schema import PolicyEvent, PolicyResponse, StateUpdateEntry


def deny(reason: str) -> PolicyResponse:
    """
    Build a DENY response with a human-readable reason.

    :param reason: Why the operation was blocked, e.g.
        ``"Read restricted to the configured allowlist."``.
    :returns: A :class:`PolicyResponse` with a DENY decision.
    """
    return {"result": "DENY", "reason": reason}


def canonical_tool_name(tool_name: str, prefixes: tuple[str, ...]) -> str:
    """
    Strip the first matching server prefix to get the canonical name.

    :param tool_name: Raw tool name, e.g. ``"mcp__google__drive_file_get"`` or
        ``"google__drive_file_get"``.
    :param prefixes: Prefixes to try, longest-first.
    :returns: The canonical name (``"drive_file_get"``), or *tool_name*
        unchanged when no prefix matches.
    """
    for prefix in prefixes:
        if tool_name.startswith(prefix):
            return tool_name[len(prefix) :]
    return tool_name


def parse_result_payload(data: Any) -> Any:  # type: ignore[explicit-any]
    """
    Extract and parse the tool output from a ``tool_result`` event.

    Handles the server-side shape (``{"result": "<json-or-text>"}``, value
    stringified) and the runner-side shape (raw string / already-structured).

    :param data: The raw ``event["data"]`` on a ``tool_result`` event.
    :returns: The parsed structure when the payload was JSON, else the raw value.
    """
    inner = data
    if isinstance(data, dict) and "result" in data:
        inner = data["result"]
    if isinstance(inner, str):
        with contextlib.suppress(ValueError, TypeError):
            return json.loads(inner)
    return inner


def append_updates(
    new_ids: set[str],
    tracked: object,
    state_key: str,
) -> list[StateUpdateEntry]:
    """
    Build APPEND state-updates for IDs not already tracked.

    :param new_ids: IDs discovered in this result.
    :param tracked: Current value of the session-state list (honored only when
        it is a list).
    :param state_key: Session-state key to append under.
    :returns: One APPEND entry per genuinely-new ID, sorted; empty when nothing
        is new.
    """
    already = set(tracked) if isinstance(tracked, list) else set()
    return [
        {"key": state_key, "action": "append", "value": rid} for rid in sorted(new_ids - already)
    ]


@dataclass(frozen=True)
class ParsedToolCall:  # type: ignore[explicit-any]  # synthesized __init__ has an Any arg
    """
    The fields a ``_decide_*`` helper needs from a ``tool_call`` event.

    :param canonical: Canonical tool name with the server prefix stripped, e.g.
        ``"drive_file_get"``.
    :param raw_tool: Original tool name as sent, e.g.
        ``"mcp__google__drive_file_get"`` (used verbatim in DENY messages).
    :param args: The tool arguments dict, e.g. ``{"document_id": "1AbC"}``
        (empty dict when absent or non-dict).
    """

    canonical: str
    raw_tool: str
    args: dict[str, Any]  # type: ignore[explicit-any]


def parse_tool_call(event: PolicyEvent, prefixes: tuple[str, ...]) -> ParsedToolCall | None:
    """
    Extract the canonical name, raw name, and args from a ``tool_call`` event.

    :param event: A ``tool_call`` policy event.
    :param prefixes: Server prefixes to strip for canonicalization.
    :returns: A :class:`ParsedToolCall` when the event carries a string tool
        name, else ``None`` (the caller abstains).
    """
    data = event.get("data")
    if not isinstance(data, dict):
        return None
    raw_tool = data.get("name")
    if not isinstance(raw_tool, str):
        return None
    args = data.get("arguments")
    args = args if isinstance(args, dict) else {}
    return ParsedToolCall(canonical_tool_name(raw_tool, prefixes), raw_tool, args)
