"""
Tests for :func:`omnigent.runtime.tool_output.cap_tool_output` — the canonical
size cap applied to every ``function_call_output`` producer's ``output`` field.
Each assertion is chosen so the corresponding production breakage turns it red.
"""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest

from omnigent.runtime.mcp_tool_result import encode_mcp_image_result
from omnigent.runtime.tool_output import MAX_TOOL_OUTPUT_BYTES, cap_tool_output
from omnigent.runtime.tool_result_replay import (
    document_omitted_placeholder,
    image_omitted_placeholder,
    tool_result_content_blocks,
)
from tests._image_fixtures import _TINY_JPEG_BASE64, _TINY_PNG_BASE64

_TRUNCATION_MARKER = "[output truncated by omnigent:"


def test_cap_tool_output_passes_through_when_within_cap() -> None:
    """A tool result at or under the cap is returned unchanged (same object)."""
    small = "hello world"
    # `is` (not just ==) proves no re-encode/copy on the common path.
    assert cap_tool_output(small) is small
    # Exactly at the cap is still within bounds — the check is `<=`, so a
    # full-size-but-not-over result must hit the same no-copy passthrough
    # (`is`), not fall into the truncation branch (which builds a new string).
    at_cap = "x" * MAX_TOOL_OUTPUT_BYTES
    assert cap_tool_output(at_cap) is at_cap
    assert _TRUNCATION_MARKER not in cap_tool_output(at_cap)


def test_cap_tool_output_truncates_when_over_cap() -> None:
    """An over-cap result is truncated to the cap plus a byte-accurate notice."""
    over = 50_000
    big = "x" * (MAX_TOOL_OUTPUT_BYTES + over)
    capped = cap_tool_output(big)
    # The kept prefix is exactly the first MAX_TOOL_OUTPUT_BYTES bytes...
    assert capped.startswith("x" * MAX_TOOL_OUTPUT_BYTES)
    # ...followed by the notice naming how many bytes were dropped. If `over`
    # is reported wrong, the byte arithmetic in cap_tool_output regressed.
    assert _TRUNCATION_MARKER in capped
    assert f"{over} of {MAX_TOOL_OUTPUT_BYTES + over} bytes omitted" in capped
    # The whole capped string stays bounded: kept bytes + the short notice,
    # never the multi-MB original. A failure here means truncation didn't fire.
    assert len(capped.encode("utf-8")) < MAX_TOOL_OUTPUT_BYTES + over


def test_cap_tool_output_truncates_on_a_character_boundary() -> None:
    """Truncation never splits a multibyte UTF-8 char (no decode error / U+FFFD)."""
    # "€" is 3 UTF-8 bytes. Sizing the string so the byte cap lands mid-char
    # forces the boundary logic: cap+1 chars => 3*(cap+1) bytes, well over cap,
    # and MAX_TOOL_OUTPUT_BYTES is not a multiple of 3, so the cap splits a char.
    euros = "€" * (MAX_TOOL_OUTPUT_BYTES + 1)
    capped = cap_tool_output(euros)
    # decode("utf-8") on the kept prefix would have raised / inserted U+FFFD if
    # a partial char survived; assert clean euros only before the notice.
    kept = capped.split("\n\n" + _TRUNCATION_MARKER)[0]
    assert "�" not in kept
    assert set(kept) == {"€"}
    # The kept prefix is the largest whole-char run within the byte cap.
    assert len(kept.encode("utf-8")) <= MAX_TOOL_OUTPUT_BYTES
    assert len(kept.encode("utf-8")) > MAX_TOOL_OUTPUT_BYTES - 3


@pytest.mark.parametrize("length", [1024, MAX_TOOL_OUTPUT_BYTES, 8 * MAX_TOOL_OUTPUT_BYTES])
def test_ascii_tool_output_does_not_allocate_an_encoded_copy(length: int) -> None:
    encoded_characters = 0

    class CountingText(str):
        def encode(self, encoding: str = "utf-8", errors: str = "strict") -> bytes:
            nonlocal encoded_characters
            encoded_characters += len(self)
            return super().encode(encoding, errors)

    output = CountingText("x" * length)
    expected = "x" * min(length, MAX_TOOL_OUTPUT_BYTES)
    if length > MAX_TOOL_OUTPUT_BYTES:
        expected += (
            f"\n\n[output truncated by omnigent: {length - MAX_TOOL_OUTPUT_BYTES} "
            f"of {length} bytes omitted]"
        )

    assert cap_tool_output(output) == expected
    assert encoded_characters == 0


@pytest.mark.parametrize("output", ["", "x\x00\nxyz", "caf\u00e9", "x\u20ac\U0001f642end"])
@pytest.mark.parametrize("max_bytes", [-1, 0, 1, 2, 3, 4, 7, 16])
def test_plain_tool_output_preserves_exact_utf8_cap(output: str, max_bytes: int) -> None:
    encoded = output.encode("utf-8")
    expected = output
    if len(encoded) > max_bytes:
        expected = encoded[:max_bytes].decode("utf-8", errors="ignore") + (
            f"\n\n[output truncated by omnigent: {len(encoded) - max_bytes} "
            f"of {len(encoded)} bytes omitted]"
        )

    assert cap_tool_output(output, max_bytes=max_bytes) == expected


@pytest.mark.parametrize("is_error", [False, True])
def test_cap_image_history_preserves_text_after_oversized_image(is_error: bool) -> None:
    output = encode_mcp_image_result(
        [
            {"type": "text", "text": "before"},
            {"type": "image", "mimeType": "image/png", "data": "A" * MAX_TOOL_OUTPUT_BYTES},
            {"type": "text", "text": "Required trailing instruction: choose blue."},
        ],
        is_error=is_error,
    )
    capped = cap_tool_output(output)
    assert len(capped.encode("utf-8")) <= MAX_TOOL_OUTPUT_BYTES
    blocks = tool_result_content_blocks(capped).blocks
    assert blocks is not None
    if is_error:
        assert blocks.pop(0) == {"type": "text", "text": "Error:"}
    assert blocks[0] == {"type": "text", "text": "before"}
    assert "omitted from history" in blocks[1]["text"]
    assert blocks[2] == {"type": "text", "text": "Required trailing instruction: choose blue."}


def test_cap_image_history_retains_images_that_fit_in_order() -> None:
    output = encode_mcp_image_result(
        [
            {"type": "image", "mimeType": "image/png", "data": _TINY_PNG_BASE64},
            {"type": "text", "text": "between"},
            {"type": "image", "mimeType": "image/png", "data": "A" * MAX_TOOL_OUTPUT_BYTES},
            {"type": "text", "text": "after"},
        ],
        is_error=True,
    )
    capped = cap_tool_output(output)
    assert len(capped.encode("utf-8")) <= MAX_TOOL_OUTPUT_BYTES
    assert json.loads(capped)["isError"] is True
    blocks = tool_result_content_blocks(capped).blocks
    assert blocks is not None
    assert blocks[0] == {"type": "text", "text": "Error:"}
    assert blocks[1]["source"]["data"] == _TINY_PNG_BASE64
    assert blocks[2] == {"type": "text", "text": "between"}
    assert "omitted from history" in blocks[3]["text"]
    assert blocks[4] == {"type": "text", "text": "after"}
    assert cap_tool_output(capped) == capped


@pytest.mark.parametrize("is_error", [False, True])
@pytest.mark.parametrize("canonical_input", [False, True])
@pytest.mark.parametrize("omitted_images", [1, 2, 3])
def test_cap_image_history_stops_at_exact_serialized_boundary(
    is_error: bool, canonical_input: bool, omitted_images: int
) -> None:
    content: list[dict[str, Any]] = [
        {"type": "text", "text": 'Before: "\u00e9"\n'},
        *[
            {
                "type": "image",
                "mimeType": "image/jpeg",
                "data": _TINY_JPEG_BASE64,
                "annotations": {"title": title},
            }
            for title in ("one", "two", "six")
        ],
        {"type": "text", "text": "After: \u2603"},
    ]
    output = encode_mcp_image_result(content, is_error=is_error)
    if not canonical_input:
        output = json.dumps(json.loads(output), ensure_ascii=False, separators=(",", ":"))
    expected_content = list(content)
    for index in range(1, omitted_images + 1):
        expected_content[index] = {
            "type": "text",
            "text": image_omitted_placeholder("image/jpeg"),
        }
    if omitted_images == 3:
        if is_error:
            expected_content.insert(0, {"type": "text", "text": "Error:"})
        expected = json.dumps(expected_content)
    else:
        expected = encode_mcp_image_result(expected_content, is_error=is_error)

    assert cap_tool_output(output, max_bytes=len(expected.encode("utf-8"))) == expected


@pytest.mark.parametrize("image_count", [128, 256, 512])
def test_cap_image_history_serialization_work_is_linear(
    monkeypatch: pytest.MonkeyPatch, image_count: int
) -> None:
    output = encode_mcp_image_result(
        [
            {"type": "image", "mimeType": "image/png", "data": _TINY_PNG_BASE64}
            for _ in range(image_count)
        ],
        is_error=True,
    )
    original_dumps = json.dumps
    serialized_bytes = 0

    def counting_dumps(value: object, *args: Any, **kwargs: Any) -> str:
        nonlocal serialized_bytes
        serialized = original_dumps(value, *args, **kwargs)
        serialized_bytes += len(serialized.encode("utf-8"))
        return serialized

    # Count the real serializer's work, including every envelope rebuild.
    monkeypatch.setattr(json, "dumps", counting_dumps)
    capped = cap_tool_output(output, max_bytes=16 * 1024)

    assert _TRUNCATION_MARKER in capped
    assert serialized_bytes <= 4 * len(output.encode("utf-8"))


def test_cap_ordinary_json_with_image_field_uses_existing_byte_cap() -> None:
    output = json.dumps({"content": "A" * MAX_TOOL_OUTPUT_BYTES, "image": "ordinary data"})
    assert cap_tool_output(output).startswith(output[:MAX_TOOL_OUTPUT_BYTES])
    assert _TRUNCATION_MARKER in cap_tool_output(output)


def _pdf_document(size_bytes: int) -> dict[str, Any]:
    pdf = b"%PDF-1.4\n" + b"0" * size_bytes
    return {
        "type": "document",
        "source": {
            "type": "base64",
            "media_type": "application/pdf",
            "data": base64.b64encode(pdf).decode(),
        },
    }


# Escaping 200,000 CJK chars would take 1.2 MB, but their UTF-8 form fits the cap.
@pytest.mark.parametrize(
    "text", ["PDF file read: /tmp/report.pdf", "\u6f22" * 200_000], ids=["ascii", "cjk"]
)
def test_cap_document_history_keeps_read_result_valid_json(text: str) -> None:
    read_result = [{"type": "text", "text": text}, _pdf_document(2 * MAX_TOOL_OUTPUT_BYTES)]
    output = json.dumps(read_result, ensure_ascii=False, separators=(",", ":"))

    capped = cap_tool_output(output)

    assert len(capped.encode("utf-8")) <= MAX_TOOL_OUTPUT_BYTES
    assert _TRUNCATION_MARKER not in capped
    assert tool_result_content_blocks(capped).blocks == [
        {"type": "text", "text": text},
        {"type": "text", "text": document_omitted_placeholder("application/pdf")},
    ]
    assert cap_tool_output(capped) == capped


def test_cap_document_history_parses_once_and_reuses_retained_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = json.dumps(
        [{"type": "text", "text": "read"}, _pdf_document(8 * MAX_TOOL_OUTPUT_BYTES)]
    )
    original_raw_decode, original_dumps = json.JSONDecoder.raw_decode, json.dumps
    parsed_chars = 0
    serialized_bytes = 0

    def counting_raw_decode(decoder: json.JSONDecoder, text: str, index: int = 0) -> Any:
        nonlocal parsed_chars
        value, end = original_raw_decode(decoder, text, index)
        parsed_chars += end - index
        return value, end

    def counting_dumps(value: object, *args: Any, **kwargs: Any) -> str:
        nonlocal serialized_bytes
        serialized = original_dumps(value, *args, **kwargs)
        serialized_bytes += len(serialized.encode("utf-8"))
        return serialized

    # The server runs this cap on its event loop, so it must not decode twice or re-encode data.
    monkeypatch.setattr(json.JSONDecoder, "raw_decode", counting_raw_decode)
    monkeypatch.setattr(json, "dumps", counting_dumps)
    capped = cap_tool_output(output)

    assert (
        capped
        == "["
        + json.dumps({"type": "text", "text": "read"})
        + ","
        + json.dumps({"type": "text", "text": document_omitted_placeholder("application/pdf")})
        + "]"
    )
    assert parsed_chars <= len(output)
    assert serialized_bytes < 4096


def test_cap_document_history_bounds_media_type_label(monkeypatch: pytest.MonkeyPatch) -> None:
    document = _pdf_document(1024)
    document["source"]["media_type"] = "\U0001f642" * (2 * MAX_TOOL_OUTPUT_BYTES)
    output = json.dumps([{"type": "text", "text": "read"}, document], ensure_ascii=False)
    original_dumps = json.dumps
    serialized_bytes = 0

    def counting_dumps(value: object, *args: Any, **kwargs: Any) -> str:
        nonlocal serialized_bytes
        serialized = original_dumps(value, *args, **kwargs)
        serialized_bytes += len(serialized.encode("utf-8"))
        return serialized

    monkeypatch.setattr(json, "dumps", counting_dumps)
    capped = cap_tool_output(output)

    assert tool_result_content_blocks(capped).blocks == [
        {"type": "text", "text": "read"},
        {"type": "text", "text": document_omitted_placeholder(None)},
    ]
    assert serialized_bytes < 4096


def test_cap_long_array_stops_scanning_for_documents(monkeypatch: pytest.MonkeyPatch) -> None:
    output = json.dumps([{"type": "text", "text": "x" * 1024}] * 4096 + [_pdf_document(1024)])
    original_raw_decode = json.JSONDecoder.raw_decode
    decoded_values = 0

    def counting_raw_decode(decoder: json.JSONDecoder, text: str, index: int = 0) -> Any:
        nonlocal decoded_values
        decoded_values += 1
        return original_raw_decode(decoder, text, index)

    monkeypatch.setattr(json.JSONDecoder, "raw_decode", counting_raw_decode)
    capped = cap_tool_output(output)

    assert capped.startswith(output[:MAX_TOOL_OUTPUT_BYTES])
    assert _TRUNCATION_MARKER in capped
    assert decoded_values <= 1024


def test_cap_document_history_omits_largest_documents_first() -> None:
    small = _pdf_document(1_000)
    content = [small, {"type": "text", "text": "between"}, _pdf_document(MAX_TOOL_OUTPUT_BYTES)]
    placeholder = {"type": "text", "text": document_omitted_placeholder("application/pdf")}
    expected = "[" + ",".join(map(json.dumps, [small, content[1], placeholder])) + "]"

    capped = cap_tool_output(json.dumps(content), max_bytes=len(expected))

    assert capped == expected
    blocks = tool_result_content_blocks(capped).blocks
    assert blocks is not None
    assert blocks[0]["source"]["data"] == small["source"]["data"]


@pytest.mark.parametrize(
    "output",
    [
        "[" * (MAX_TOOL_OUTPUT_BYTES + 1),
        json.dumps([_pdf_document(MAX_TOOL_OUTPUT_BYTES)])[:-1],
        json.dumps([_pdf_document(MAX_TOOL_OUTPUT_BYTES)]) + "]",
    ],
    ids=["deeply-nested", "unterminated", "trailing-data"],
)
def test_cap_invalid_json_array_uses_existing_byte_cap(output: str) -> None:
    capped = cap_tool_output(output)
    assert capped.startswith(output[:MAX_TOOL_OUTPUT_BYTES])
    assert _TRUNCATION_MARKER in capped


def test_cap_non_base64_document_uses_existing_byte_cap() -> None:
    document = {
        "type": "document",
        "source": {
            "type": "text",
            "media_type": "text/plain",
            "data": "A" * MAX_TOOL_OUTPUT_BYTES,
        },
    }
    capped = cap_tool_output(json.dumps([document]))
    assert capped.startswith(json.dumps([document])[:MAX_TOOL_OUTPUT_BYTES])
    assert _TRUNCATION_MARKER in capped
