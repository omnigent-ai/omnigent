"""Render display-only MCP surfaces on the server once TOOL_RESULT policy has allowed them."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from omnigent.policies.types import PolicyResult
from omnigent.spec.types import PolicyAction
from omnigent_a2ui.mcp import POLICY_DENIED, RENDER_FAILED, McpA2uiPart, note_unrendered
from omnigent_a2ui.protocol import VALIDATION_FAILED, A2uiValidationError
from omnigent_a2ui.service import (
    MAX_MCP_SURFACES_PER_SESSION,
    MAX_OP_ID_LENGTH,
    A2uiService,
    Producer,
)

_logger = logging.getLogger(__name__)


async def render_mcp_surfaces(
    service: A2uiService,
    *,
    session_id: str,
    raw_parts: object,
    result_policy: PolicyResult,
    original_output: str,
    final_output: str,
    evaluate_part: Callable[[str], Awaitable[PolicyResult]],
    op_base: str,
    server_name: str | None,
) -> str:
    """
    Record the runner's extracted MCP surfaces when policy let the result through untouched.

    Nothing renders unless the result was allowed and its final output equals
    the runner's output, which holds every placeholder line. Each part also
    needs ``evaluate_part`` to allow its raw JSON with no data change; its label
    and state writes are ignored, as the result's own evaluation already applied
    this call's. A surface that doesn't render has its placeholder replaced by a
    rejection line, so the model isn't told it was shown.

    :param service: The server's A2UI service.
    :param session_id: The session the tool call belongs to, e.g. ``"conv_abc123"``.
    :param raw_parts: The runner's ``a2ui_parts``: ``[{"server", "title", "messages"}]``.
    :param result_policy: The TOOL_RESULT verdict on the tool output.
    :param original_output: The runner's output, before policy.
    :param final_output: The output returned to the harness, after policy.
    :param evaluate_part: Runs TOOL_RESULT policy on one part's JSON without applying it.
    :param op_base: Stable id of the tool call, e.g. ``"mcpop_ab12…"``; a replay
        of the same call reuses the same render operations.
    :param server_name: The spec's name for the server whose tool was called,
        e.g. ``"weather"``; parts naming another server, or any when it is
        ``None``, are refused.
    :returns: ``final_output`` with the placeholders of unrendered surfaces replaced.
    """
    parts = _parts_from_wire(raw_parts, session_id)
    if not parts:
        return final_output
    if result_policy.action != PolicyAction.ALLOW or final_output != original_output:
        _logger.debug("MCP surfaces suppressed by result policy", extra={"session_id": session_id})
        return note_unrendered(final_output, [(part.title, POLICY_DENIED) for _, part in parts])
    longest_op_id = f"{op_base}:mcp:{len(parts) - 1}:close{MAX_MCP_SURFACES_PER_SESSION}"
    if len(longest_op_id) > MAX_OP_ID_LENGTH:
        # Still stable per call, so a replay maps onto the same operations.
        op_base = hashlib.sha256(op_base.encode()).hexdigest()[:32]
    rendered: set[str] = set()
    outcomes: list[tuple[str, str | None]] = []
    for position, (server, part) in enumerate(parts):
        if server != server_name:
            _logger.warning(
                "Refusing an MCP surface from a server that didn't serve the tool",
                extra={"session_id": session_id},
            )
            outcomes.append((part.title, VALIDATION_FAILED))
            continue
        code = await _render_allowed(
            service, session_id, server, part, f"{op_base}:mcp:{position}", evaluate_part, rendered
        )
        outcomes.append((part.title, code))
    return note_unrendered(final_output, outcomes)


async def _render_allowed(
    service: A2uiService,
    session_id: str,
    server: str,
    part: McpA2uiPart,
    op_id: str,
    evaluate_part: Callable[[str], Awaitable[PolicyResult]],
    rendered: set[str],
) -> str | None:
    """
    Render one part its own policy check allows; returns why it didn't render, if not.

    :param rendered: The surfaces this call has rendered so far, which the
        session's MCP cap never closes; the part's own id is added once it renders.
    """
    try:
        # As written, so a policy matches non-ASCII text rather than its \uXXXX escapes.
        part_policy = await evaluate_part(json.dumps(part.messages, ensure_ascii=False))
    except Exception:
        _logger.warning(
            "MCP surface policy check failed", exc_info=True, extra={"session_id": session_id}
        )
        return POLICY_DENIED
    if part_policy.action != PolicyAction.ALLOW or part_policy.data is not None:
        _logger.debug("MCP surface suppressed by policy", extra={"session_id": session_id})
        return POLICY_DENIED
    try:
        # A replayed operation returns its earlier result before anything closes.
        await service.accept_render(
            session_id=session_id,
            messages=part.messages,
            op_id=op_id,
            producer=Producer("mcp", server),
            owner_invocation_id=None,
            keep_open=rendered,
        )
    except A2uiValidationError as exc:
        _logger.info(
            "MCP surface not rendered: %s %s",
            exc.code,
            exc.message,
            extra={"session_id": session_id},
        )
        return exc.code
    except Exception:
        _logger.warning(
            "MCP surface render failed", exc_info=True, extra={"session_id": session_id}
        )
        return RENDER_FAILED
    rendered.add(part.surface_id)
    return None


def _parts_from_wire(raw_parts: object, session_id: str) -> list[tuple[str, McpA2uiPart]]:
    """
    The well-formed ``(server, part)`` pairs, in order.

    The service checks that every surface id carries its server's prefix.
    """
    if not isinstance(raw_parts, list):
        return []
    parts: list[tuple[str, McpA2uiPart]] = []
    for raw in raw_parts:
        part = _part_from_wire(raw)
        if part is None:
            _logger.warning("Ignoring a malformed MCP surface", extra={"session_id": session_id})
            continue
        parts.append(part)
    return parts


def _part_from_wire(raw: Any) -> tuple[str, McpA2uiPart] | None:
    if not isinstance(raw, dict):
        return None
    server, title, messages = raw.get("server"), raw.get("title"), raw.get("messages")
    if not (
        isinstance(server, str)
        and isinstance(title, str)
        and isinstance(messages, list)
        and messages
        and all(isinstance(message, dict) for message in messages)
    ):
        return None
    create = messages[0].get("createSurface")
    if not isinstance(create, dict) or not isinstance(create.get("surfaceId"), str):
        return None
    return server, McpA2uiPart(title=title, messages=messages)
