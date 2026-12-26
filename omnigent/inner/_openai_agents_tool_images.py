"""Model-input unwrapping for MCP image tool results on the OpenAI Agents SDK."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, TypeAlias

from omnigent.runtime.mcp_tool_result import (
    McpImageResult,
    decode_mcp_image_result,
    native_image_payload,
)

from .async_utils import run_sync_on_thread

_ENVELOPE_MARKER = "__omnigent_mcp_image_result__"
_ReplayItem: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]


def has_mcp_image_tool_output(items: Sequence[object]) -> bool:
    """Return whether *items* contains any candidate MCP image ``function_call_output``."""
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "function_call_output":
            continue
        output = item.get("output")
        if isinstance(output, (str, dict)) and _ENVELOPE_MARKER in output:
            return True
    return False


def _decode_tool_output_envelope(raw_output: object) -> McpImageResult | None:
    if isinstance(raw_output, dict):
        return decode_mcp_image_result(raw_output)
    if not isinstance(raw_output, str) or _ENVELOPE_MARKER not in raw_output:
        return None
    try:
        parsed = json.loads(raw_output)
    except (TypeError, ValueError):
        return None
    return decode_mcp_image_result(parsed)


def _format_tool_label(tool_name: str, call_id: str) -> str:
    if tool_name and call_id:
        return f"{tool_name} ({call_id})"
    return tool_name or call_id or "tool"


def unwrap_mcp_tool_image_inputs(
    items: list[_ReplayItem],
    *,
    use_responses: bool,
    supports_vision: bool,
) -> list[_ReplayItem]:
    """Unwrap MCP image envelopes in ``function_call_output`` items for model consumption.

    For Responses API models, valid images become ``input_image`` parts inside
    ``function_call_output``. For Chat Completions models (whose SDK converter
    drops non-text tool parts, and where providers such as Gemini reject images
    in ``role: "tool"`` messages), tool outputs stay text-only and a synthetic
    ``role: "user"`` message carrying the images is appended after each
    contiguous tool-output batch so parallel ``tool_call_id`` sequences remain
    unbroken. Non-vision models fall back to text-only tool outputs.
    """
    call_names: dict[str, str] = {}
    for item in items:
        if isinstance(item, dict) and item.get("type") == "function_call":
            cid = item.get("call_id") or item.get("id")
            name = item.get("name")
            if isinstance(cid, str) and cid and isinstance(name, str) and name:
                call_names[cid] = name

    rewritten: list[_ReplayItem] = []
    pending_user_parts: list[_ReplayItem] = []

    def _flush_pending_user_images() -> None:
        if pending_user_parts:
            rewritten.append(
                {
                    "type": "message",
                    "role": "user",
                    "content": list(pending_user_parts),
                }
            )
            pending_user_parts.clear()

    for item in items:
        if not isinstance(item, dict) or item.get("type") != "function_call_output":
            _flush_pending_user_images()
            rewritten.append(item)
            continue

        image_result = _decode_tool_output_envelope(item.get("output"))
        if image_result is None:
            rewritten.append(item)
            continue

        ordered_parts: list[_ReplayItem] = (
            [{"type": "input_text", "text": "Error:"}] if image_result.is_error else []
        )
        text_lines: list[str] = []
        image_parts: list[_ReplayItem] = []
        for block in image_result.content:
            if block["type"] == "image":
                mime = str(block["mimeType"])
                payload = (
                    native_image_payload(str(block["data"]), mime) if supports_vision else None
                )
                if payload is not None:
                    part: _ReplayItem = {
                        "type": "input_image",
                        "image_url": f"data:{mime};base64,{payload}",
                    }
                    ordered_parts.append(part)
                    image_parts.append(part)
                    continue
                reason = (
                    "invalid or oversized image payload"
                    if supports_vision
                    else "image input not enabled"
                )
                text = f"[{mime} image omitted: {reason}]"
            else:
                text = str(block["text"])
            ordered_parts.append({"type": "input_text", "text": text})
            text_lines.append(text)

        if not image_parts:
            fallback_lines = (["Error:"] if image_result.is_error else []) + text_lines
            rewritten.append({**item, "output": "\n".join(fallback_lines)})
            continue

        if use_responses:
            rewritten.append({**item, "output": ordered_parts})
            continue

        raw_cid = item.get("call_id") or item.get("id")
        call_id = raw_cid if isinstance(raw_cid, str) else ""
        label = _format_tool_label(call_names.get(call_id, ""), call_id)
        body_lines = text_lines or [f"[Image returned by tool {label}]"]
        tool_lines = (["Error:"] if image_result.is_error else []) + body_lines
        rewritten.append({**item, "output": "\n".join(tool_lines)})

        header = (
            f"[Error image returned by tool {label}]"
            if image_result.is_error
            else f"[Image returned by tool {label}]"
        )
        pending_user_parts.append({"type": "input_text", "text": header})
        pending_user_parts.extend(image_parts)

    _flush_pending_user_images()
    return rewritten


async def prepare_tool_images(
    items: list[_ReplayItem], *, supports_vision: bool, use_responses: bool
) -> list[_ReplayItem]:
    """Only send images for explicitly configured model IDs, including turn overrides."""
    if not has_mcp_image_tool_output(items):
        return items
    # Image validation decodes pixel data. Keep it off the streaming event loop.
    return await run_sync_on_thread(
        unwrap_mcp_tool_image_inputs,
        items,
        use_responses=use_responses,
        supports_vision=supports_vision,
    )
