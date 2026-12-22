"""Tests for the opaque-column compression codec (``omnigent.db.compression``).

Covers the frame format, the raw/zstd threshold, and — critically — that
values written before a column was migrated (unframed ``TEXT``) still decode
unchanged, so the ``TEXT`` → ``BLOB`` migration needs no backfill.
"""

from __future__ import annotations

import json
import random
import string

import pytest
from sqlalchemy.dialects import mysql, sqlite
from sqlalchemy.dialects.postgresql import psycopg, psycopg2

from omnigent.db.compression import (
    _MIN_COMPRESS_BYTES,
    CompressedText,
    EncryptedTextPayload,
    decode,
    encode,
    encode_encrypted,
)


def test_encrypted_envelopes_require_a_deployment_decryptor() -> None:
    encrypted = EncryptedTextPayload(b"\xff\x00opaque", {"provider": "example", "key_id": "key-7"})
    envelope = encode_encrypted(encrypted)
    with pytest.raises(ValueError, match="configured decryptor"):
        decode(envelope)
    with pytest.raises(ValueError, match="configured decryptor"):
        CompressedText().process_result_value(envelope, None)

    # The deployment owns encryption; this callback checks the codec's handoff.
    def decrypt(payload: EncryptedTextPayload) -> str:
        assert payload == encrypted
        return "café"

    def encrypt(plaintext: str) -> EncryptedTextPayload:
        assert plaintext == "café"
        return encrypted

    codec = CompressedText(max_stored_bytes=len(envelope), encrypt=encrypt, decrypt=decrypt)
    assert codec.process_result_value(codec.process_bind_param("café", None), None) == "café"
    smaller = CompressedText(max_stored_bytes=len(envelope) - 1, encrypt=encrypt, decrypt=decrypt)
    with pytest.raises(ValueError, match="size limit"):
        smaller.process_bind_param("café", None)
    assert decode(memoryview(envelope), decrypt=decrypt, max_decoded_bytes=5) == "café"
    with pytest.raises(ValueError, match="size limit"):
        decode(envelope, decrypt=decrypt, max_decoded_bytes=4)


@pytest.mark.parametrize(
    "envelope",
    [b"\x00\x02", b"\x00\x02\x00\x00\x00\x10{}", b"\x00\x02\x00\x00\x00\x02{}x", b"\x00\x03text"],
)
def test_invalid_envelopes_never_fall_back_to_plaintext(envelope: bytes) -> None:
    with pytest.raises(ValueError):
        decode(envelope)


@pytest.mark.parametrize("write_content_size", [False, True])
def test_bounded_decode_limits_zstd_frames(write_content_size: bool) -> None:
    import zstandard

    packed = zstandard.ZstdCompressor(write_content_size=write_content_size).compress(b"x" * 2048)
    framed = b"\x00\x01" + packed
    assert decode(framed, max_decoded_bytes=2048) == "x" * 2048
    with pytest.raises((ValueError, zstandard.ZstdError)):
        decode(framed, max_decoded_bytes=1024)
    with pytest.raises(zstandard.ZstdError):
        decode(framed[:-1], max_decoded_bytes=2048)


@pytest.mark.parametrize("value", ["é" * 10, ("é" * 10).encode(), b"\x00\x00" + b"x" * 20])
def test_bounded_decode_limits_legacy_and_raw_values(value: str | bytes) -> None:
    with pytest.raises(ValueError, match="size limit"):
        decode(value, max_decoded_bytes=15)


def test_none_round_trips() -> None:
    """``None`` encodes to ``None`` and decodes back to ``None``."""
    assert encode(None) is None
    assert decode(None) is None


@pytest.mark.parametrize(
    "value",
    [
        "",
        "x",
        json.dumps(["--dangerously-skip-permissions"]),  # small -> stored raw
        json.dumps({"input_tokens": 128345, "output_tokens": 6789, "total_tokens": 135134}),
        "café — naïve — 日本語 — 🎉 " * 5,  # multibyte utf-8
        json.dumps({"history": [{"turn": i, "note": f"entry {i}"} for i in range(300)]}),
    ],
    ids=["empty", "single-char", "small-raw", "usage-json", "unicode", "large-json"],
)
def test_round_trip(value: str) -> None:
    """Every payload decodes back to exactly what was encoded."""
    assert decode(encode(value)) == value


def test_small_values_stored_raw_large_values_compressed() -> None:
    """Sub-threshold payloads use the raw codec; larger ones use zstd."""
    small = "a" * (_MIN_COMPRESS_BYTES - 1)
    large = json.dumps({f"k{i}": f"value padding {i}" for i in range(200)})
    small_blob, large_blob = encode(small), encode(large)
    assert small_blob is not None and large_blob is not None
    assert small_blob[1] == 0x00, "small payload should be stored uncompressed"
    assert large_blob[1] == 0x01, "large payload should be zstd-compressed"
    # The whole point: the compressed blob is meaningfully smaller than raw.
    assert len(large_blob) < len(large.encode("utf-8"))


def test_framed_values_start_with_nul_sentinel() -> None:
    """New values carry the NUL sentinel that distinguishes them from legacy text."""
    blob = encode(json.dumps({"a": 1}))
    assert blob is not None and blob[0] == 0x00


def test_legacy_unframed_bytes_decode_unchanged() -> None:
    """Pre-migration UTF-8 bytes (no sentinel) pass through untouched."""
    legacy = b'{"input_tokens":5,"note":"written before migration"}'
    assert decode(legacy) == legacy.decode("utf-8")


def test_legacy_str_decodes_unchanged() -> None:
    """SQLite dynamic typing hands back legacy rows as ``str``; pass them through."""
    assert decode('{"legacy":"sqlite"}') == '{"legacy":"sqlite"}'


def test_memoryview_is_accepted() -> None:
    """Some drivers return binary columns as ``memoryview``."""
    blob = encode("x" * 200)
    assert blob is not None
    assert decode(memoryview(blob)) == "x" * 200
    assert decode(memoryview(b'{"legacy":1}')) == '{"legacy":1}'


def test_empty_bytes_decode_to_empty_string() -> None:
    """A legacy empty ``TEXT`` value (empty bytes) decodes to ``''``."""
    assert decode(b"") == ""


def _incompressible_text(length: int) -> str:
    """Seeded high-entropy text, which zstd cannot shrink much."""
    rng = random.Random(42)
    return "".join(rng.choices(string.ascii_letters + string.digits, k=length))


def test_compressed_text_without_limits_accepts_any_size() -> None:
    codec = CompressedText()
    value = _incompressible_text(100_000)
    assert codec.process_result_value(codec.process_bind_param(value, None), None) == value


def test_compressed_text_max_stored_bytes_bounds_framed_writes() -> None:
    codec = CompressedText(max_stored_bytes=65_535)
    # Compressible text far above the stored limit still fits once compressed.
    value = "x" * (1024 * 1024)
    assert codec.process_result_value(codec.process_bind_param(value, None), None) == value
    value = _incompressible_text(100_000)
    assert len(encode(value)) > 65_535
    with pytest.raises(ValueError, match="size limit"):
        codec.process_bind_param(value, None)
    # Reads are not size-checked: legacy and framed values already stored still decode.
    assert codec.process_result_value(b"x" * 65_536, None) == "x" * 65_536
    assert codec.process_result_value(encode(value), None) == value


@pytest.mark.parametrize("value", ["x" * 10, _incompressible_text(2048)], ids=["raw", "zstd"])
def test_compressed_text_max_stored_bytes_is_inclusive(value: str) -> None:
    stored = len(encode(value))
    assert CompressedText(max_stored_bytes=stored).process_bind_param(value, None) == encode(value)
    with pytest.raises(ValueError, match="size limit"):
        CompressedText(max_stored_bytes=stored - 1).process_bind_param(value, None)


@pytest.mark.parametrize(
    "dialect",
    [sqlite.dialect(), mysql.dialect(), psycopg.dialect()],
    ids=["sqlite", "mysql", "psycopg"],
)
@pytest.mark.parametrize(
    "column",
    [
        CompressedText(),
        CompressedText().with_variant(CompressedText(max_stored_bytes=65_535), "mysql"),
        CompressedText(max_stored_bytes=4_096, bounded_binary=True),
    ],
    ids=["plain", "with_variant", "bounded_binary"],
)
def test_compressed_text_result_processor_decodes_every_stored_shape(dialect, column) -> None:
    """Rows are decoded by the processor SQLAlchemy calls per value, not by
    process_result_value, so it must accept every shape a driver returns."""
    convert = column.dialect_impl(dialect).result_processor(dialect, None)
    text = _incompressible_text(2048)

    assert convert(encode(text)) == text
    assert convert(encode("short")) == "short"
    assert convert(memoryview(encode(text))) == text
    assert convert(b"legacy text") == "legacy text"
    assert convert("legacy text") == "legacy text"
    assert convert(None) is None
    for stored in (encode(text), memoryview(encode(text)), b"legacy text", "legacy text", None):
        assert convert(stored) == column.process_result_value(stored, None)


def test_compressed_text_result_processor_keeps_the_decryptor_and_driver_conversion() -> None:
    envelope = encode_encrypted(EncryptedTextPayload(b"sealed", {"key_id": "key-7"}))
    column = CompressedText(encrypt=lambda _: None, decrypt=lambda payload: "opened")
    assert (
        column.dialect_impl(mysql.dialect()).result_processor(mysql.dialect(), None)(envelope)
        == "opened"
    )

    # psycopg2 returns memoryview and SQLAlchemy converts it first; that step is kept.
    convert = (
        CompressedText()
        .dialect_impl(psycopg2.dialect())
        .result_processor(psycopg2.dialect(), None)
    )
    assert convert(memoryview(encode("short"))) == "short"
    assert convert(None) is None
