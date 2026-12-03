"""Display-only A2UI surfaces that managed MCP tools return as embedded resources."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, TypeGuard

from mcp.types import (
    CallToolResult,
    ContentBlock,
    EmbeddedResource,
    TextContent,
    TextResourceContents,
)

from omnigent.runtime.mcp_tool_result import decode_mcp_image_result
from omnigent.spec.types import AgentSpec
from omnigent_a2ui.protocol import (
    LIMIT_EXCEEDED,
    MAX_CALL_BYTES,
    VALIDATION_FAILED,
    A2uiValidationError,
    apply_batch,
    mcp_surface_prefix,
    message_target,
    surface_title,
)

A2UI_MIME_TYPE = "application/a2ui+json"
# Rejection codes the server reports for a surface it didn't render.
POLICY_DENIED = "POLICY_DENIED"
RENDER_FAILED = "RENDER_FAILED"
# Checked on the raw resource texts before any is parsed.
MAX_RESOURCES_PER_RESULT = 8
MAX_RESULT_BYTES = 2 * MAX_CALL_BYTES


@dataclass(frozen=True)
class _Collection:
    """Wire parts (``{"server", "title", "messages"}``) from one runner ``/mcp/execute`` call."""

    parts: list[dict[str, Any]]
    server_name: str


_collection: ContextVar[_Collection | None] = ContextVar("a2ui_mcp_collection", default=None)


@dataclass(frozen=True)
class McpA2uiPart:
    """
    One self-contained surface from an MCP tool result.

    :param title: One-line label shown in the placeholder, e.g. ``"Weather"``.
    :param messages: A2UI v1.0 messages whose ``surfaceId`` values are already
        prefixed, e.g. ``"mcp:weather:main"``.
    """

    title: str
    messages: list[dict[str, Any]]

    @property
    def surface_id(self) -> str:
        """The prefixed id the part creates, e.g. ``"mcp:weather:main"``."""
        return self.messages[0]["createSurface"]["surfaceId"]


class _RejectedPart(Exception):
    """An A2UI-typed resource that is not a usable self-contained surface."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class _RawBudget:
    """The resources and raw bytes one tool result may still parse."""

    resources: int = MAX_RESOURCES_PER_RESULT
    total_bytes: int = MAX_RESULT_BYTES

    def admit(self, block: EmbeddedResource) -> str:
        """The resource's text to parse; raises ``_RejectedPart`` when it is over budget."""
        if self.resources == 0:
            raise _RejectedPart(LIMIT_EXCEEDED)
        self.resources -= 1
        resource = block.resource
        if not isinstance(resource, TextResourceContents):
            raise _RejectedPart(VALIDATION_FAILED)
        size = len(resource.text.encode("utf-8", "surrogatepass"))
        if size > MAX_CALL_BYTES or size > self.total_bytes:
            raise _RejectedPart(LIMIT_EXCEEDED)
        self.total_bytes -= size
        return resource.text


def spec_server_name(spec: AgentSpec, tool_name: str) -> str | None:
    """
    The spec's name for the MCP server serving ``tool_name``, e.g. ``"jira"``.

    The longest name matching ``tool_name``'s ``<name>__`` prefix wins, as in the
    MCP manager's routing, so ``a__b__x`` is ``a__b``'s tool even beside ``a``.
    Surfaces are namespaced with it on the runner and checked against it on the
    server; pooled connections keep the name of the spec that opened them.
    """
    matching = [
        config.name
        for config in spec.mcp_servers or []
        if config.transport != "registry" and tool_name.startswith(f"{config.name}__")
    ]
    return max(matching, key=len, default=None)


def placeholder_line(title: str) -> str:
    """The line that stands in for an extracted surface, e.g. ``"[A2UI surface: Weather]"``."""
    return f"[A2UI surface: {title}]"


def rejection_line(code: str) -> str:
    """The line that replaces an unusable surface: ``"[A2UI surface rejected: <code>]"``."""
    return f"[A2UI surface rejected: {code}]"


def note_unrendered(output: str, outcomes: list[tuple[str, str | None]]) -> str:
    """
    Replace the placeholder of each surface that didn't render with its rejection line.

    :param output: The tool output the model gets, plain text or an image envelope.
    :param outcomes: ``(title, code)`` for each part in result order; ``code`` is
        ``None`` for a part that rendered. Placeholders are matched in that order,
        so two parts with the same title keep their own outcome.
    :returns: ``output`` with those lines replaced; a placeholder that policy
        removed is skipped.
    """
    if all(code is None for _, code in outcomes):
        return output
    # An image envelope is JSON, which escapes characters a title may hold.
    encode = _json_escaped if _is_image_envelope(output) else str
    pieces: list[str] = []
    cursor = 0
    for title, code in outcomes:
        placeholder = encode(placeholder_line(title))
        found = output.find(placeholder, cursor)
        if found < 0:
            continue
        line = placeholder if code is None else encode(rejection_line(code))
        pieces += [output[cursor:found], line]
        cursor = found + len(placeholder)
    return "".join(pieces) + output[cursor:]


def has_a2ui_parts(result: CallToolResult) -> bool:
    """Whether ``result`` holds an A2UI resource, from block and MIME types alone."""
    return any(_is_a2ui_block(block) for block in result.content)


def extract_a2ui_parts(
    result: CallToolResult, *, server_name: str
) -> tuple[CallToolResult, list[McpA2uiPart]]:
    """
    Pull A2UI surfaces out of an MCP result before it is flattened to text.

    Each ``application/a2ui+json`` embedded resource becomes a placeholder line,
    or a rejection line when it is not a self-contained surface or is past the
    result's raw budget. On an ``isError`` result the resources are dropped
    with no placeholder or note.

    :param result: The raw ``CallToolResult`` from the MCP server.
    :param server_name: The configured MCP server name, e.g. ``"weather"``; it
        namespaces surface ids as ``mcp:{server_name}:{surfaceId}``.
    :returns: ``(cleaned result, extracted parts)``. The
        result is returned as-is when it holds no A2UI resources.
    """
    if not has_a2ui_parts(result):
        return result, []
    content: list[ContentBlock] = []
    parts: list[McpA2uiPart] = []
    budget = _RawBudget()
    for block in result.content:
        if not _is_a2ui_block(block):
            content.append(block)
            continue
        if result.isError:
            continue
        try:
            part = _parse_part(budget.admit(block), server_name)
        except _RejectedPart as rejected:
            content.append(TextContent(type="text", text=rejection_line(rejected.code)))
            continue
        parts.append(part)
        content.append(TextContent(type="text", text=placeholder_line(part.title)))
    return result.model_copy(update={"content": content}), parts


@contextmanager
def collect_a2ui_parts(server_name: str) -> Iterator[list[dict[str, Any]]]:
    """
    Extract A2UI surfaces from MCP results formatted inside this block.

    :param server_name: The calling spec's name for the server, e.g. ``"jira"``,
        which namespaces the surfaces. A pooled connection keeps the name of
        the spec that opened it, so it is never used.
    :returns: A list that fills with ``{"server", "title", "messages"}`` wire
        parts, one per surface the block's MCP calls returned.
    """
    collection = _Collection(parts=[], server_name=server_name)
    token = _collection.set(collection)
    try:
        yield collection.parts
    finally:
        _collection.reset(token)


async def strip_collected_a2ui_parts(result: CallToolResult) -> CallToolResult:
    """
    Move ``result``'s A2UI surfaces into the active collector.

    Validating a surface can take a while, so a result with surfaces to collect
    is extracted off the event loop.

    :param result: The raw ``CallToolResult``, before ``_format_call_result``.
    :returns: The cleaned result, or ``result`` unchanged when no collector is
        active, so callers outside an A2UI-enabled call keep today's output.
    """
    collection = _collection.get()
    if collection is None or not has_a2ui_parts(result):
        return result
    name = collection.server_name
    cleaned, parts = await asyncio.to_thread(extract_a2ui_parts, result, server_name=name)
    collection.parts.extend(
        {"server": name, "title": part.title, "messages": part.messages} for part in parts
    )
    return cleaned


def _is_image_envelope(output: str) -> bool:
    try:
        return decode_mcp_image_result(json.loads(output)) is not None
    except (ValueError, RecursionError):
        return False


def _json_escaped(text: str) -> str:
    return json.dumps(text)[1:-1]


def _is_a2ui_block(block: ContentBlock) -> TypeGuard[EmbeddedResource]:
    return isinstance(block, EmbeddedResource) and block.resource.mimeType == A2UI_MIME_TYPE


def _parse_part(text: str, server_name: str) -> McpA2uiPart:
    """Parse one resource's text into a part that creates and fills exactly one surface."""
    try:
        messages = json.loads(text)
    except (ValueError, RecursionError):
        raise _RejectedPart(VALIDATION_FAILED) from None
    if not isinstance(messages, list) or not messages:
        raise _RejectedPart(VALIDATION_FAILED)
    try:
        targets = [message_target(message) for message in messages]
    except A2uiValidationError as exc:
        raise _RejectedPart(exc.code) from None
    surface_ids = {surface_id for _, surface_id in targets}
    operations = [operation for operation, _ in targets]
    if (
        len(surface_ids) != 1
        or operations.count("createSurface") != 1
        or "updateComponents" not in operations
    ):
        raise _RejectedPart(VALIDATION_FAILED)
    prefixed = f"{mcp_surface_prefix(server_name)}{surface_ids.pop()}"
    prefixed_messages = [
        {**message, operation: {**message[operation], "surfaceId": prefixed}}
        for message, operation in zip(messages, operations, strict=True)
    ]
    try:
        # Self-contained, so it must validate on its own; session limits wait for the render.
        apply_batch(prefixed_messages, {})
    except A2uiValidationError as exc:
        raise _RejectedPart(exc.code) from None
    except RecursionError:
        # Nesting deep enough to exhaust the validator's recursion must not fail the tool call.
        raise _RejectedPart(VALIDATION_FAILED) from None
    # The title the service stores, so the placeholder and the transcript agree.
    return McpA2uiPart(
        title=surface_title(prefixed_messages, prefixed), messages=prefixed_messages
    )
