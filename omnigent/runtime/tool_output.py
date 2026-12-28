"""Canonical cap for a ``function_call_output``'s ``output``, applied by every
producer so a multi-MB tool result can't become one giant SSE frame."""

import json
import re
from typing import Any

from omnigent.runtime.mcp_tool_result import decode_mcp_image_result, encode_mcp_image_result
from omnigent.runtime.tool_result_replay import (
    document_omitted_placeholder,
    image_omitted_placeholder,
)
from omnigent.util.json_types import JsonObject

# 1 MiB: bounds AP's streamed/persisted mirror; the model's own view stays full.
MAX_TOOL_OUTPUT_BYTES = 1024 * 1024
# Content-block results are short; longer arrays are ordinary tool data and are truncated.
_MAX_CONTENT_BLOCKS = 1024
_DECODER = json.JSONDecoder()
_WHITESPACE = re.compile(r"[ \t\n\r]*")


def cap_tool_output(output: str, *, max_bytes: int | None = None) -> str:
    """Cap *output* to *max_bytes* UTF-8 on a char boundary (AP's mirror cap by default)."""
    if max_bytes is None:
        max_bytes = MAX_TOOL_OUTPUT_BYTES
    # ASCII character counts and slices are byte-accurate without an encoded copy.
    encoded = output if output.isascii() else output.encode("utf-8")
    if len(encoded) <= max_bytes:
        return output
    try:
        start = _skip_whitespace(output, 0)
        if output.startswith("[", start):
            capped = _cap_document_blocks(output, start, max_bytes)
        else:
            capped = _cap_image_envelope(json.loads(output), max_bytes)
    except (ValueError, TypeError, RecursionError):
        capped = None
    if capped is not None:
        output = capped
        encoded = output if output.isascii() else output.encode("utf-8")
        if len(encoded) <= max_bytes:
            return output
    omitted = len(encoded) - max_bytes
    # Drop a partial trailing multibyte char left by slicing on a byte boundary.
    prefix = encoded[:max_bytes]
    kept = prefix if isinstance(prefix, str) else prefix.decode("utf-8", errors="ignore")
    return f"{kept}\n\n[output truncated by omnigent: {omitted} of {len(encoded)} bytes omitted]"


def _cap_image_envelope(parsed: object, max_bytes: int) -> str | None:
    """Omit large history images before truncating text that follows them."""
    result = decode_mcp_image_result(parsed)
    if result is None:
        return None
    content: list[JsonObject] = list(result.content)
    image_bytes = {
        index: len(json.dumps(block).encode("utf-8"))
        for index, block in enumerate(content)
        if block["type"] == "image"
    }
    image_indices = sorted(image_bytes, key=image_bytes.__getitem__, reverse=True)
    envelope_bytes = 0
    if len(image_indices) > 1:
        # Only multiple images can retain an envelope. Default JSON separators
        # add ", " between blocks; replacing one changes only its encoded size.
        envelope_bytes = (
            len(encode_mcp_image_result([], is_error=result.is_error).encode("utf-8"))
            + sum(image_bytes.values())
            + sum(
                len(json.dumps(block).encode("utf-8"))
                for block in content
                if block["type"] != "image"
            )
            + 2 * (len(content) - 1)
        )
    for remaining, index in enumerate(image_indices):
        block = content[index]
        content[index] = {
            "type": "text",
            "text": image_omitted_placeholder(str(block["mimeType"])),
        }
        if remaining + 1 < len(image_indices):
            envelope_bytes += len(json.dumps(content[index]).encode("utf-8")) - image_bytes[index]
            if envelope_bytes <= max_bytes:
                return encode_mcp_image_result(content, is_error=result.is_error)
        else:
            if result.is_error:
                content = [{"type": "text", "text": "Error:"}, *content]
            return json.dumps(content)
    return None


def _cap_document_blocks(output: str, start: int, max_bytes: int) -> str | None:
    """Omit base64 documents, largest first, so a capped content-block list stays valid JSON."""
    elements = _array_elements(output, start)
    if elements is None:
        return None
    documents = {
        index for index, (block, _, _) in enumerate(elements) if _is_base64_document(block)
    }
    kept_chars = sum(
        end - begin for index, (_, begin, end) in enumerate(elements) if index not in documents
    )
    # A character is at least one UTF-8 byte, so text that cannot fit is never sliced.
    if not documents or kept_chars > max_bytes:
        return None
    ascii_output = output.isascii()
    sizes = [
        end - begin if ascii_output else _utf8_bytes(output[begin:end])
        for _, begin, end in elements
    ]
    total_bytes = sum(sizes) + len(elements) + 1
    placeholders: dict[int, str] = {}
    for index in sorted(documents, key=sizes.__getitem__, reverse=True):
        media_type = elements[index][0]["source"].get("media_type")
        placeholders[index] = json.dumps(
            {
                "type": "text",
                "text": document_omitted_placeholder(
                    media_type if isinstance(media_type, str) else None
                ),
            }
        )
        total_bytes += len(placeholders[index]) - sizes[index]
        if total_bytes <= max_bytes:
            break
    # Kept blocks reuse their original JSON text instead of being re-encoded.
    return (
        "["
        + ",".join(
            placeholders.get(index) or output[begin:end]
            for index, (_, begin, end) in enumerate(elements)
        )
        + "]"
    )


def _array_elements(output: str, start: int) -> list[tuple[Any, int, int]] | None:
    """Parse the JSON array at *start* into ``(value, begin, end)`` spans; ``None`` if too long."""
    elements: list[tuple[Any, int, int]] = []
    index = _skip_whitespace(output, start + 1)
    while not output.startswith("]", index):
        if len(elements) == _MAX_CONTENT_BLOCKS:
            return None
        if elements:
            if not output.startswith(",", index):
                raise ValueError("expected ',' between JSON array elements")
            index = _skip_whitespace(output, index + 1)
        value, end = _DECODER.raw_decode(output, index)
        elements.append((value, index, end))
        index = _skip_whitespace(output, end)
    if _skip_whitespace(output, index + 1) != len(output):
        raise ValueError("unexpected data after JSON array")
    return elements


def _is_base64_document(block: object) -> bool:
    if not isinstance(block, dict) or block.get("type") != "document":
        return False
    source = block.get("source")
    return isinstance(source, dict) and source.get("type") == "base64"


def _skip_whitespace(text: str, index: int) -> int:
    match = _WHITESPACE.match(text, index)
    return match.end() if match else index


def _utf8_bytes(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode("utf-8"))
