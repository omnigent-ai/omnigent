"""Tests for persisted tool-result normalization and image-payload plausibility."""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest

from omnigent.runtime import tool_result_replay as trc
from tests._image_fixtures import (
    _TINY_CMYK_JPEG_BASE64,
    _TINY_GIF_BASE64,
    _TINY_JPEG_BASE64,
    _TINY_PNG_BASE64,
    _TINY_PROGRESSIVE_GRAY_JPEG_BASE64,
    _TINY_PROGRESSIVE_JPEG_BASE64,
    _TINY_WEBP_BASE64,
    mcp_call_output,
)


def test_collapsed_oversized_image_logs_shape_without_the_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Collapsing a payload leaves a breadcrumb, but never the payload.

    Dropping content silently would make a shrunken transcript
    unexplainable after the fact, so the collapse logs at debug level
    with the object's shape, declared media type, and size. The payload
    itself must never reach the logs.

    Patches ``_logger.debug`` directly rather than using caplog, matching
    the other log assertions in this module: caplog depends on handler /
    propagation state that other tests' logging setup can disturb.
    """
    oversized = base64.b64encode(b"not an image payload " * 2_000).decode()
    captured: list[str] = []
    monkeypatch.setattr(
        trc._logger,
        "debug",
        lambda msg, *args: captured.append(msg % args),
    )
    block = trc._oversized_invalid_image_placeholder(
        {"type": "image", "data": oversized, "mimeType": "image/jpeg"}
    )
    assert block is not None
    assert len(captured) == 1
    message = captured[0]
    assert "collapsed oversized invalid image" in message
    assert "'image/jpeg'" in message
    assert str(len(oversized)) in message
    assert "'data'" in message and "'mimeType'" in message
    assert oversized[:64] not in message
    # A sub-threshold payload is not collapsed, so it logs nothing.
    captured.clear()
    small = base64.b64encode(b"\xff\xd8\xff" + b"\x00" * 64).decode()
    assert (
        trc._oversized_invalid_image_placeholder(
            {"type": "image", "data": small, "mimeType": "image/jpeg"}
        )
        is None
    )
    assert captured == []


def test_image_payload_gate_accepts_and_rejects() -> None:
    """
    What the payload gate does and does not check.

    It enforces four things — a known declared media type, strict base64, the
    byte floor, and the declared type's magic bytes (with WebP's ``WEBP`` at
    offset 8) — and nothing about container internals. So a truncated or
    CRC-corrupted payload that keeps its signature is *accepted*; the cases
    below pin both halves of that contract.
    """
    gate = trc._is_supported_image_payload
    for mime_type, payload in (
        ("image/png", _TINY_PNG_BASE64),
        ("image/jpeg", _TINY_JPEG_BASE64),
        ("image/gif", _TINY_GIF_BASE64),
        ("image/webp", _TINY_WEBP_BASE64),
        ("image/jpeg", _TINY_PROGRESSIVE_JPEG_BASE64),
        ("image/jpeg", _TINY_PROGRESSIVE_GRAY_JPEG_BASE64),
        ("image/jpeg", _TINY_CMYK_JPEG_BASE64),
    ):
        assert gate(payload, mime_type), mime_type
        # Every real fixture clears the floor — that is how it was chosen.
        assert len(base64.b64decode(payload)) >= trc._MIN_IMAGE_BYTES
    # Rejected: unknown type, bad base64, non-image bytes, MIME/signature
    # mismatch either way round.
    assert not gate(base64.b64encode(b"<svg/>" * 8).decode(), "image/svg+xml")
    assert not gate("!!! not base64 !!!", "image/png")
    assert not gate(base64.b64encode(b"plain text " * 8).decode(), "image/png")
    assert not gate(_TINY_PNG_BASE64, "image/jpeg")
    assert not gate(_TINY_JPEG_BASE64, "image/png")
    # Rejected: below the byte floor, even with the right signature.
    for magic, mime_type in (
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"\xff\xd8\xff", "image/jpeg"),
        (b"GIF89a", "image/gif"),
    ):
        assert len(magic) < trc._MIN_IMAGE_BYTES
        assert not gate(base64.b64encode(magic).decode(), mime_type)
    # Rejected: a RIFF container that is not WebP, and a bare RIFF/WEBP header.
    assert not gate(
        base64.b64encode(b"RIFF" + b"\x00" * 4 + b"AVI " + b"\x00" * 40).decode(), "image/webp"
    )
    assert not gate(base64.b64encode(b"RIFF\x00\x00\x00\x00WEBP").decode(), "image/webp")
    # Accepted by design: signature intact, container corrupt or cut short.
    corrupted_png = bytearray(base64.b64decode(_TINY_PNG_BASE64))
    corrupted_png[20] ^= 0xFF
    assert gate(base64.b64encode(bytes(corrupted_png)).decode(), "image/png")
    assert gate(base64.b64encode(base64.b64decode(_TINY_JPEG_BASE64)[:100]).decode(), "image/jpeg")
    assert gate(
        base64.b64encode(base64.b64decode(_TINY_JPEG_BASE64) + b"\x00\x00").decode(),
        "image/jpeg",
    )


def test_tool_result_content_blocks_rehydrates_only_block_arrays() -> None:
    """Only a non-empty list of text/image/PDF block dicts rehydrates; else ``None``."""

    def fn(output: str) -> list[dict[str, Any]] | None:
        """Normalize *output*, asserting nothing was dropped."""
        rehydrated = trc.tool_result_content_blocks(output)
        assert rehydrated.dropped_oversized_image is False
        return rehydrated.blocks

    # An image content-block array rehydrates to the parsed list.
    assert fn('[{"type":"image","source":{"type":"base64","data":"AAA"}}]') == [
        {"type": "image", "source": {"type": "base64", "data": "AAA"}}
    ]
    # A text block array rehydrates too.
    assert fn('[{"type":"text","text":"hi"}]') == [{"type": "text", "text": "hi"}]
    # Plain text is not JSON → keep the raw string.
    assert fn("file written") is None
    # A JSON string / number / object is not a block array → keep raw.
    assert fn('"just a string"') is None
    assert fn("42") is None
    assert fn('{"type":"image"}') is None
    # An empty array carries nothing to rehydrate.
    assert fn("[]") is None
    # A list whose entries are not typed block dicts is not a block array.
    assert fn('["a","b"]') is None
    assert fn('[{"no_type":1}]') is None
    # A typed block the API does not accept in a tool_result stays a raw
    # string, so resume keeps sending exactly what it sent before.
    assert fn('[{"type":"file","path":"/x"}]') is None

    def pdf_block(data: str, media_type: str = "application/pdf") -> dict[str, Any]:
        """Build a base64 document block like Claude Code's PDF Read result."""
        source = {"type": "base64", "media_type": media_type, "data": data}
        return {"type": "document", "source": source}

    pdf = base64.b64encode(b"%PDF-1.4\n" + b"0" * 301).decode()
    wrapped = "\n".join(pdf[i : i + 76] for i in range(0, len(pdf), 76))
    text_block = {"type": "text", "text": "PDF file read: report.pdf"}
    # A base64 PDF rehydrates as a document block with canonical base64.
    assert fn(json.dumps([text_block, pdf_block(wrapped)])) == [text_block, pdf_block(pdf)]
    assert fn(json.dumps([pdf_block(pdf.rstrip("="))])) == [pdf_block(pdf)]
    # Document blocks the API would reject keep the raw string.
    assert fn(json.dumps([pdf_block("[application/pdf content omitted]")])) is None
    assert fn(json.dumps([pdf_block(pdf, "text/plain")])) is None
    assert fn(json.dumps([pdf_block("")])) is None
    pdf_source = pdf_block(pdf)["source"]
    for source in (
        "not an object",
        {"type": "url", "url": "https://example.com/report.pdf"},
        {**pdf_source, "data": 1234},
        {key: value for key, value in pdf_source.items() if key != "type"},
    ):
        assert fn(json.dumps([{"type": "document", "source": source}])) is None, source


def test_strip_unparseable_image_output_negatives_are_byte_for_byte() -> None:
    """
    Direct negative: only a truncated *image* payload is ever collapsed.

    The prefix is not a licence to restructure errored results in general.
    Anything that is not an unparseable image payload — plain text, an
    errored message, non-image JSON, a text block array, and an intact
    image (which must stay rehydratable) — comes back identical.
    """
    strip = trc.strip_unparseable_image_output
    b64 = _TINY_PNG_BASE64
    intact_source = json.dumps(
        [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": b64},
            }
        ],
        separators=(",", ":"),
    )
    for output in (
        "file written",
        "Error: tool exploded",
        'Error: {"foo":1}',
        'Error: [{"type":"text","text":"nope"}]',
        intact_source,
        f"Error: {intact_source}",
        json.dumps({"type": "image", "data": b64, "mimeType": "image/png"}),
    ):
        assert strip(output) == output, output[:60]
    # Positive control, with and without the prefix.
    truncated = '[{"type":"image","source":{"type":"base64","data":"' + b64
    assert strip(truncated) != truncated
    assert b64 not in strip(truncated)
    assert b64 not in strip(f"Error: {truncated}")


def test_mcp_error_prefix_constant_matches_the_real_formatter() -> None:
    """
    The prefix constant tracks the formatter that actually emits it.

    ``claude_native`` hardcodes the prefix rather than importing it —
    ``omnigent.tools.mcp`` builds it inline as an f-string, and importing
    that module from the transcript builder would couple two layers for a
    seven-character string. This asserts the duplication stays honest, so
    changing the formatter's wording fails here instead of silently
    reopening the base64 leak.
    """
    from mcp.types import TextContent

    errored = mcp_call_output(TextContent(type="text", text="boom"), is_error=True)
    plain = mcp_call_output(TextContent(type="text", text="boom"))
    assert errored == f"{trc._MCP_ERROR_PREFIX}{plain}"
    assert not plain.startswith(trc._MCP_ERROR_PREFIX)


def test_truncated_image_detection_keys_on_shape_not_tokens() -> None:
    """The collapse guard matches an image block's shape, not loose tokens.

    Both persisted spellings must collapse when clipped — Anthropic
    ``source.data`` and the bare MCP ``data``/``mimeType`` — while malformed
    JSON that merely mentions the words is left alone.
    """
    strip = trc.strip_unparseable_image_output
    payload = "iVBORw0KGgo" + "A" * 4_000
    clipped = {
        "anthropic source": '[{"type":"image","source":{"type":"base64","data":"' + payload,
        "mcp bare data": '{"type":"image","data":"' + payload,
        "mcp with mimeType first": '{"mimeType":"image/png","type":"image","data":"' + payload,
        "errored mcp": 'Error: {"type":"image","data":"' + payload,
        "spaced keys": '{"type" : "image", "data" : "' + payload,
    }
    for label, output in clipped.items():
        collapsed = strip(output)
        assert collapsed != output, label
        assert payload[:64] not in collapsed, label
        assert "omitted from history" in collapsed, label
    untouched = {
        # Mentions both words but is not an image block.
        "kind/encoding decoy": '{"kind":"image","encoding":"base64","data":"' + payload,
        "truncated text block": '{"type":"text","text":"hello wor',
        # Clipped before the payload key: nothing to stand down.
        "no data key yet": '{"type":"image","mimeType":"image/pn',
        "plain prose": "file written",
    }
    for label, output in untouched.items():
        assert strip(output) == output, label


@pytest.mark.parametrize("is_error", [False, True])
@pytest.mark.parametrize("whitespace", ["", " \t\r\n", "\u2003\v"])
def test_clipped_envelope_decodes_blocks_without_copying_suffixes(
    monkeypatch: pytest.MonkeyPatch, is_error: bool, whitespace: str
) -> None:
    """Each complete block is decoded from the original envelope at its offset."""
    blocks: list[dict[str, object]] = [
        {"type": "text", "text": f"row {index}: commas, braces {{}}"} for index in range(64)
    ]
    prefix = trc.encode_mcp_image_result([], is_error=is_error)[:-2]
    output = (
        prefix
        + whitespace
        + f",{whitespace}".join(json.dumps(block) for block in blocks)
        + f',{whitespace}{{"type":"image","data":"clipped'
    )
    decode = json.JSONDecoder.raw_decode
    calls: list[tuple[bool, int]] = []

    def record_decode(decoder: json.JSONDecoder, text: str, idx: int = 0) -> tuple[Any, int]:
        calls.append((text is output, idx))
        return decode(decoder, text, idx)

    with monkeypatch.context() as patch:
        patch.setattr(json.JSONDecoder, "raw_decode", record_decode)
        normalized = trc.strip_unparseable_image_output(output)

    assert len(calls) == len(blocks) + 1
    assert all(original and offset > 0 for original, offset in calls)
    assert [offset for _, offset in calls] == sorted(offset for _, offset in calls)
    expected: list[dict[str, object]] = [
        *([{"type": "text", "text": "Error:"}] if is_error else []),
        *blocks,
        {"type": "text", "text": trc.image_omitted_placeholder(None)},
    ]
    assert json.loads(normalized) == expected
    assert trc.tool_result_content_blocks(output) == trc.RehydratedContent(
        expected, dropped_oversized_image=True
    )


@pytest.mark.parametrize(
    "tail",
    ["", " \t", ",", ", \t", "]}", " invalid", ',{"type":"text","text":"clipped'],
)
def test_clipped_envelope_does_not_recover_without_an_image_payload(tail: str) -> None:
    prefix = trc.encode_mcp_image_result([], is_error=False)[:-2]
    output = prefix + '{"type":"text","text":"complete"}' + tail
    assert trc._clipped_image_envelope(output) is None


@pytest.mark.parametrize(
    "spell",
    ["canonical", "line-wrapped", "unpadded", "spaced"],
)
def test_normal_base64_variants_are_accepted_and_canonicalized(spell: str) -> None:
    """Wrapped or unpadded base64 is normal producer output, not corruption.

    Strict decoding rejects both, which used to turn a perfectly good screenshot
    into an omission placeholder. The emitted block carries the canonical
    spelling so a provider cannot reject the original's formatting.
    """
    canonical = base64.b64encode(base64.b64decode(_TINY_PNG_BASE64)).decode()
    payload = {
        "canonical": canonical,
        "line-wrapped": "\n".join(canonical[i : i + 76] for i in range(0, len(canonical), 76)),
        "unpadded": canonical.rstrip("="),
        "spaced": " ".join(canonical[i : i + 40] for i in range(0, len(canonical), 40)),
    }[spell]

    assert trc.canonical_image_payload(payload, "image/png") == canonical
    block = trc._image_block_from_object(
        {"type": "image", "data": payload, "mimeType": "image/png"}
    )
    assert block == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": canonical},
    }


def test_unusable_payloads_stay_omitted() -> None:
    """Malformed, mismatched, unsupported and clipped payloads are still refused."""
    truncated = _TINY_PNG_BASE64[: len(_TINY_PNG_BASE64) // 2]
    for payload, mime in (
        ("!!! not base64 !!!", "image/png"),
        (base64.b64encode(b"plain text here" * 4).decode(), "image/png"),
        (_TINY_PNG_BASE64, "image/svg+xml"),
        (base64.b64encode(b"\x89PNG\r\n\x1a\n").decode(), "image/png"),
        (_TINY_PNG_BASE64, "image/jpeg"),
    ):
        assert trc.canonical_image_payload(payload, mime) is None
    # A clipped payload may still decode; it must not pass as a PNG.
    assert trc.canonical_image_payload(truncated, "image/png") is None or (
        base64.b64decode(trc.canonical_image_payload(truncated, "image/png") or "").startswith(
            b"\x89PNG\r\n\x1a\n"
        )
    )


@pytest.mark.parametrize(
    ("block_type", "media_type"),
    [("image", "image/png"), ("document", "application/pdf")],
)
def test_sanitize_replayed_image_blocks_downgrades_the_compaction_marker(
    block_type: str, media_type: str
) -> None:
    """A compaction-stripped image or PDF nested in a tool_result becomes text."""
    marker = f"[{media_type} content omitted from the compaction snapshot]"
    content = [
        {
            "type": "tool_result",
            "tool_use_id": "toolu_img",
            "content": [
                {
                    "type": block_type,
                    "source": {"type": "base64", "media_type": media_type, "data": marker},
                }
            ],
        }
    ]

    sanitized = trc.sanitize_replayed_image_blocks(content)

    inner = sanitized[0]["content"][0]
    assert inner["type"] == "text"
    assert media_type in inner["text"]
    assert marker not in json.dumps(sanitized)


def test_sanitize_replayed_image_blocks_preserves_valid_payloads() -> None:
    """A still-valid image or PDF survives sanitization, canonicalized in place."""
    pdf_data = base64.b64encode(b"%PDF-1.4\n0").decode()
    pdf_source = {"type": "base64", "media_type": "application/pdf", "data": pdf_data}
    pdf_block = {"type": "document", "source": pdf_source}
    unpadded_pdf = {"type": "document", "source": {**pdf_source, "data": pdf_data.rstrip("=")}}
    content = [
        {"type": "text", "text": "keep me"},
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": _TINY_PNG_BASE64},
        },
        pdf_block,
        unpadded_pdf,
    ]

    sanitized = trc.sanitize_replayed_image_blocks(content)

    assert sanitized[0] == {"type": "text", "text": "keep me"}
    assert sanitized[1]["type"] == "image"
    assert sanitized[1]["source"]["media_type"] == "image/png"
    assert sanitized[2] == sanitized[3] == pdf_block


def test_sanitize_replayed_image_blocks_downgrades_bare_mcp_shape() -> None:
    """A stripped MCP ``data``/``mimeType`` image block becomes text too."""
    marker = "[image/png content omitted from the compaction snapshot]"
    content = [{"type": "image", "data": marker, "mimeType": "image/png"}]

    sanitized = trc.sanitize_replayed_image_blocks(content)

    assert sanitized[0]["type"] == "text"
    assert "image/png" in sanitized[0]["text"]
    assert marker not in json.dumps(sanitized)


def test_sanitize_replayed_image_blocks_leaves_tool_use_input_untouched() -> None:
    """A ``tool_use.input`` shaped like an image block is not rewritten.

    The compacted-message path runs for assistant content, which carries
    ``tool_use`` blocks. Their ``input`` is opaque structured data — a value
    that merely looks like ``{"type": "image", ...}`` must survive verbatim.
    """
    tool_input = {"type": "image", "data": "not-base64", "media_type": "image/png"}
    content = [
        {
            "type": "tool_use",
            "id": "toolu_gen",
            "name": "generate_image",
            "input": tool_input,
        }
    ]

    sanitized = trc.sanitize_replayed_image_blocks(content)

    assert sanitized[0]["input"] == tool_input


def test_sanitize_replayed_image_blocks_preserves_url_source() -> None:
    """A non-base64 ``source`` (e.g. url) carries no payload and is kept."""
    content = [
        {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}},
        {"type": "document", "source": {"type": "url", "url": "https://example.com/a.pdf"}},
    ]

    sanitized = trc.sanitize_replayed_image_blocks(content)

    assert sanitized == content


def test_sanitize_replayed_image_blocks_downgrades_responses_compaction_marker() -> None:
    """Only a stripped Responses image URL is replaced; other references survive."""
    marker = "[image/png content omitted from the compaction snapshot]"
    content = [
        {"type": "input_text", "text": "before"},
        {"type": "input_image", "image_url": marker, "detail": "high"},
        {"type": "input_image", "image_url": f"data:image/png;base64,{_TINY_PNG_BASE64}"},
        {"type": "input_image", "image_url": "https://example.com/a.png"},
        {"type": "input_image", "file_id": "file_image"},
        {"type": "input_image", "image_url": f"{marker} trailing text"},
    ]
    original = json.loads(json.dumps(content))

    sanitized = trc.sanitize_replayed_image_blocks(content)

    assert sanitized[0] == content[0]
    assert sanitized[1]["type"] == "input_text"
    assert "image/png" in sanitized[1]["text"]
    assert marker not in sanitized[1]["text"]
    assert sanitized[2:] == content[2:]
    assert content == original
    assert trc.sanitize_replayed_image_blocks(sanitized) == sanitized


def test_sanitize_replayed_image_blocks_downgrades_typeless_compaction_marker() -> None:
    """A marker stripped from a data URI with no declared media type still downgrades."""
    content = [
        {
            "type": "input_image",
            "image_url": "[binary content omitted from the compaction snapshot]",
        }
    ]

    sanitized = trc.sanitize_replayed_image_blocks(content)

    assert sanitized[0]["type"] == "input_text"
    assert "image omitted" in sanitized[0]["text"]
    assert "binary" not in sanitized[0]["text"]
