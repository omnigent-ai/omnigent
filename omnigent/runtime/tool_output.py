"""Canonical cap for a ``function_call_output``'s ``output``, applied by every
producer so a multi-MB tool result can't become one giant SSE frame."""

import json

from omnigent.runtime.mcp_tool_result import decode_mcp_image_result, encode_mcp_image_result
from omnigent.runtime.tool_result_replay import (
    document_omitted_placeholder,
    image_omitted_placeholder,
)
from omnigent.util.json_types import JsonObject

# 1 MiB: bounds AP's streamed/persisted mirror; the model's own view stays full.
MAX_TOOL_OUTPUT_BYTES = 1024 * 1024


def cap_tool_output(output: str, *, max_bytes: int | None = None) -> str:
    """Cap *output* to *max_bytes* UTF-8 on a char boundary (AP's mirror cap by default)."""
    if max_bytes is None:
        max_bytes = MAX_TOOL_OUTPUT_BYTES
    # ASCII character counts and slices are byte-accurate without an encoded copy.
    encoded = output if output.isascii() else output.encode("utf-8")
    if len(encoded) <= max_bytes:
        return output
    for omit_media in (_cap_image_envelope, _cap_document_blocks):
        output = omit_media(output, max_bytes)
        encoded = output if output.isascii() else output.encode("utf-8")
        if len(encoded) <= max_bytes:
            return output
    omitted = len(encoded) - max_bytes
    # Drop a partial trailing multibyte char left by slicing on a byte boundary.
    prefix = encoded[:max_bytes]
    kept = prefix if isinstance(prefix, str) else prefix.decode("utf-8", errors="ignore")
    return f"{kept}\n\n[output truncated by omnigent: {omitted} of {len(encoded)} bytes omitted]"


def _cap_image_envelope(output: str, max_bytes: int) -> str:
    """Omit large history images before truncating text that follows them."""
    try:
        result = decode_mcp_image_result(json.loads(output))
    except (ValueError, TypeError):
        return output
    if result is None:
        return output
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
    return output


def _cap_document_blocks(output: str, max_bytes: int) -> str:
    """Omit base64 documents, largest first, so a capped content-block list stays valid JSON."""
    try:
        blocks = json.loads(output)
    except (ValueError, TypeError):
        return output
    if not isinstance(blocks, list):
        return output
    document_bytes = {
        index: _compact_json_bytes(block)
        for index, block in enumerate(blocks)
        if _is_base64_document(block)
    }
    if not document_bytes:
        return output
    total_bytes = _compact_json_bytes(blocks)
    for index in sorted(document_bytes, key=document_bytes.__getitem__, reverse=True):
        media_type = blocks[index]["source"].get("media_type")
        blocks[index] = {
            "type": "text",
            "text": document_omitted_placeholder(
                media_type if isinstance(media_type, str) else None
            ),
        }
        # Compact separators make each replacement change the list by its own size delta.
        total_bytes += _compact_json_bytes(blocks[index]) - document_bytes[index]
        if total_bytes <= max_bytes:
            break
    return json.dumps(blocks, separators=(",", ":"))


def _is_base64_document(block: object) -> bool:
    if not isinstance(block, dict) or block.get("type") != "document":
        return False
    source = block.get("source")
    return isinstance(source, dict) and source.get("type") == "base64"


def _compact_json_bytes(value: object) -> int:
    # ``ensure_ascii`` output is ASCII, so its length is its UTF-8 size.
    return len(json.dumps(value, separators=(",", ":")))
