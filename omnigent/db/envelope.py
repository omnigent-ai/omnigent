"""Storage envelope for columns that hold data a deployment may encrypt.

``docs/DATABASE_BEST_PRACTICES.md`` requires such data to be opaque bounded
bytes whose plaintext and ciphertext forms are told apart without parsing the
payload. The envelope is private to the storage layer: callers read and write
JSON values through :class:`EnvelopedJSON`, or text through
:class:`EnvelopedText`, which pack them on the way in and out.

Stored layout (bytes):

* byte 0: the envelope format, :data:`ENVELOPE_FORMAT`.
* byte 1: the variant, plaintext or ciphertext.
* **Plaintext:** the rest is the value framed by
  :func:`omnigent.db.compression.encode`: a JSON value's text, or the text itself.
* **Ciphertext:** bytes 2-3 are the big-endian length of a UTF-8 JSON
  metadata object naming what is needed to decrypt the rest (for example
  ``{"algorithm": ..., "key_id": ...}``), followed by that object and then the
  ciphertext of the same framed plaintext.

Writers store plaintext unless a deployment registers an
:class:`EnvelopeCipher`. Readers handle both variants; reading ciphertext
without a cipher raises :class:`EnvelopeCipherUnavailableError`.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Sequence
from typing import Any, Protocol

import zstandard
from sqlalchemy.engine import Dialect

from omnigent.db.bounded_binary import BoundedBinary
from omnigent.db.compression import decode, encode

DEFAULT_ENVELOPE_DOMAIN = "default"
FACTORY_ENVELOPE_DOMAIN = "factory"
ENVELOPE_CIPHER_OVERHEAD_MAX = 384
PLAINTEXT_READS: Counter[str] = Counter()
_logger = logging.getLogger(__name__)

ENVELOPE_FORMAT = 0x01
_PLAINTEXT = 0x00
_CIPHERTEXT = 0x01
# Bound on a value's JSON text. Writes above it are refused, and reads stop at
# it so a corrupt frame cannot allocate without limit.
_MAX_DECODED_BYTES = 4 * 1024 * 1024


class EnvelopeCipherUnavailableError(RuntimeError):
    """Raised when a ciphertext envelope is read without a registered cipher."""


class EnvelopeDecodeError(ValueError):
    """Stored content is permanently unreadable."""


class EnvelopeSizeError(ValueError):
    """A value exceeds its column's decoded or stored size bound."""


class EnvelopeWorkspaceError(RuntimeError):
    """A batch names a workspace other than the current scope."""


class EnvelopeCipher(Protocol):
    """Encrypts and decrypts envelope payloads for a deployment."""

    def encrypt(self, plaintext: bytes) -> tuple[dict[str, str], bytes]:
        """Return the metadata needed to decrypt, and the ciphertext."""
        ...

    def decrypt(self, metadata: dict[str, str], ciphertext: bytes) -> bytes:
        """Return plaintext, or raise EnvelopeDecodeError for permanent damage.

        Other failures mean temporary unavailability and fail the whole read.
        """
        ...


class BatchEnvelopeCipher(EnvelopeCipher, Protocol):
    """Optional batch operations, preserving input order within one workspace."""

    def encrypt_many(
        self, workspace_id: int, plaintexts: Sequence[bytes]
    ) -> list[tuple[dict[str, str], bytes]]:
        """Return one metadata and ciphertext pair per frame, or fail the whole call."""
        ...

    def decrypt_many(
        self, workspace_id: int, items: Sequence[tuple[dict[str, str], bytes]]
    ) -> list[bytes | EnvelopeDecodeError]:
        """Return frames or per-item damage; a raised exception means unavailable."""
        ...


_ciphers: dict[str, EnvelopeCipher] = {}


def set_envelope_cipher(
    cipher: EnvelopeCipher | None, *, domain: str = DEFAULT_ENVELOPE_DOMAIN
) -> None:
    """Register *cipher* for one domain; ``None`` restores plaintext writes there."""
    if cipher is None:
        _ciphers.pop(domain, None)
    else:
        _ciphers[domain] = cipher


def get_envelope_cipher(*, domain: str = DEFAULT_ENVELOPE_DOMAIN) -> EnvelopeCipher | None:
    """Return the cipher registered for a domain, or ``None``."""
    return _ciphers.get(domain)


def _ciphertext_envelope(item: tuple[dict[str, str], bytes]) -> bytes:
    metadata, ciphertext = item
    if (
        not isinstance(metadata, dict)
        or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in metadata.items()
        )
        or not isinstance(ciphertext, bytes)
        or not ciphertext
    ):
        raise EnvelopeCipherUnavailableError("invalid envelope cipher result")
    header = json.dumps(metadata, separators=(",", ":")).encode("utf-8")
    if len(header) > 0xFFFF:
        raise EnvelopeCipherUnavailableError("envelope metadata is too large")
    return (
        bytes((ENVELOPE_FORMAT, _CIPHERTEXT))
        + len(header).to_bytes(2, "big")
        + header
        + ciphertext
    )


def _wrap(framed: bytes, *, domain: str) -> bytes:
    cipher = get_envelope_cipher(domain=domain)
    if cipher is None:
        return bytes((ENVELOPE_FORMAT, _PLAINTEXT)) + framed
    try:
        return _ciphertext_envelope(cipher.encrypt(framed))
    except EnvelopeWorkspaceError:
        raise
    except Exception as exc:
        raise EnvelopeCipherUnavailableError("envelope encryption unavailable") from exc


def _parse_envelope(stored: bytes | memoryview) -> bytes | tuple[dict[str, str], bytes]:
    data = bytes(stored)
    if len(data) < 2 or data[0] != ENVELOPE_FORMAT:
        raise EnvelopeDecodeError("unknown storage envelope format")
    variant, rest = data[1], data[2:]
    if variant == _PLAINTEXT:
        return rest
    if variant != _CIPHERTEXT:
        raise EnvelopeDecodeError("unknown storage envelope variant")
    if len(rest) < 2:
        raise EnvelopeDecodeError("truncated envelope metadata")
    size = int.from_bytes(rest[:2], "big")
    if len(rest) < 2 + size:
        raise EnvelopeDecodeError("truncated envelope metadata")
    try:
        metadata = json.loads(rest[2 : 2 + size].decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise EnvelopeDecodeError("invalid envelope metadata") from exc
    if not isinstance(metadata, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in metadata.items()
    ):
        raise EnvelopeDecodeError("envelope metadata is not a string object")
    ciphertext = rest[2 + size :]
    if not ciphertext:
        raise EnvelopeDecodeError("ciphertext envelope holds no ciphertext")
    return metadata, ciphertext


def _plaintext_read(domain: str) -> None:
    if get_envelope_cipher(domain=domain) is not None:
        PLAINTEXT_READS[domain] += 1
        _logger.warning("Plaintext envelope read in cipher domain %s", domain)


def _unwrap(stored: bytes | memoryview, *, domain: str) -> bytes:
    parsed = _parse_envelope(stored)
    if isinstance(parsed, bytes):
        _plaintext_read(domain)
        return parsed
    cipher = get_envelope_cipher(domain=domain)
    if cipher is None:
        raise EnvelopeCipherUnavailableError("no envelope cipher is configured for this domain")
    try:
        framed = cipher.decrypt(*parsed)
        if not isinstance(framed, bytes):
            raise TypeError("cipher returned a non-bytes frame")
        return framed
    except EnvelopeDecodeError:
        raise
    except EnvelopeWorkspaceError:
        raise
    except Exception as exc:
        raise EnvelopeCipherUnavailableError("envelope decryption unavailable") from exc


def seal(value: Any, *, domain: str = DEFAULT_ENVELOPE_DOMAIN) -> bytes:
    """Return the envelope for a JSON-serializable *value*.

    :raises ValueError: If the value's JSON text is larger than readers accept.
    """
    text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    if len(text.encode("utf-8")) > _MAX_DECODED_BYTES:
        raise ValueError(f"value exceeds {_MAX_DECODED_BYTES} bytes of JSON")
    framed = encode(text)
    assert framed is not None
    return _wrap(framed, domain=domain)


def open_envelope(
    stored: bytes | memoryview,
    *,
    domain: str = DEFAULT_ENVELOPE_DOMAIN,
    max_decoded_bytes: int | None = None,
) -> Any:
    """Return the JSON value inside an envelope written by :func:`seal`.

    :param max_decoded_bytes: Largest JSON text to decompress, below the default limit.
    :raises ValueError: If *stored* is not a known envelope.
    :raises EnvelopeCipherUnavailableError: If it is ciphertext and no cipher
        is registered.
    """
    return _decode_frame(
        _unwrap(stored, domain=domain),
        text=False,
        max_stored_bytes=_MAX_DECODED_BYTES,
        max_decoded_bytes=max_decoded_bytes,
    )


def seal_text(text: str, *, domain: str = DEFAULT_ENVELOPE_DOMAIN) -> bytes:
    """Return the envelope for *text*, e.g. ``"Prefers tabs"``."""
    framed = encode(text)
    assert framed is not None
    return _wrap(framed, domain=domain)


def open_text(
    stored: bytes | memoryview, *, max_decoded_bytes: int, domain: str = DEFAULT_ENVELOPE_DOMAIN
) -> str:
    """Return the text inside an envelope written by :func:`seal_text`.

    :param stored: The stored envelope.
    :param max_decoded_bytes: Largest text to decompress, in UTF-8 bytes.
    :raises ValueError: If *stored* is not a well-formed text envelope, or its
        text is larger than *max_decoded_bytes*.
    :raises EnvelopeCipherUnavailableError: If it is ciphertext and no cipher
        is registered.
    """
    return _decode_frame(
        _unwrap(stored, domain=domain), text=True, max_stored_bytes=max_decoded_bytes
    )


def _decode_frame(
    framed: bytes, *, text: bool, max_stored_bytes: int, max_decoded_bytes: int | None = None
) -> Any:
    if framed[:1] != b"\x00":
        raise EnvelopeDecodeError("storage envelope holds no compression frame")
    limit = max_stored_bytes if text else max_decoded_bytes or _MAX_DECODED_BYTES
    try:
        # The limit applies while decompressing, before any JSON is parsed.
        value = decode(framed, max_decoded_bytes=limit)
        return (value or "") if text else json.loads(value or "")
    except (ValueError, zstandard.ZstdError, RecursionError) as exc:
        raise EnvelopeDecodeError("storage envelope holds unreadable content") from exc


def _decoded_limit(column: EnvelopedJSON | EnvelopedText) -> int | None:
    return column.max_decoded_bytes if isinstance(column, EnvelopedJSON) else None


def _check_workspace(workspace_id: int) -> None:
    from omnigent.db.db_models import current_workspace_id

    if workspace_id != current_workspace_id():
        raise EnvelopeWorkspaceError("envelope workspace does not match current scope")


def seal_envelope_values(
    workspace_id: int, values: Sequence[tuple[Any, EnvelopedJSON | EnvelopedText]]
) -> list[bytes]:
    """Seal a mixed page once per cipher domain, preserving each column's bounds."""
    _check_workspace(workspace_id)
    frames: list[bytes] = []
    groups: dict[str, list[int]] = {}
    for index, (value, column) in enumerate(values):
        text = (
            value
            if isinstance(column, EnvelopedText)
            else json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        )
        bound = (
            column.max_stored_bytes if isinstance(column, EnvelopedText) else _MAX_DECODED_BYTES
        )
        if len(text.encode("utf-8")) > bound:
            raise EnvelopeSizeError(f"value exceeds {bound} decoded bytes")
        frame = encode(text)
        assert frame is not None
        frames.append(frame)
        groups.setdefault(column.domain, []).append(index)
    stored = [b""] * len(values)
    for domain, indices in groups.items():
        cipher = get_envelope_cipher(domain=domain)
        batch = getattr(cipher, "encrypt_many", None)
        if batch is None:
            encoded = [_wrap(frames[index], domain=domain) for index in indices]
        else:
            try:
                results = batch(workspace_id, [frames[index] for index in indices])
                if len(results) != len(indices):
                    raise ValueError("cipher result count mismatch")
                encoded = [_ciphertext_envelope(item) for item in results]
            except EnvelopeWorkspaceError:
                raise
            except Exception as exc:
                raise EnvelopeCipherUnavailableError(
                    "batch envelope encryption unavailable"
                ) from exc
        for index, item in zip(indices, encoded, strict=True):
            if len(item) > values[index][1].max_stored_bytes:
                raise EnvelopeSizeError(
                    f"stored value exceeds {values[index][1].max_stored_bytes} bytes"
                )
            stored[index] = item
    return stored


def open_envelope_values(
    workspace_id: int,
    values: Sequence[tuple[bytes | memoryview, EnvelopedJSON | EnvelopedText]],
) -> list[Any | EnvelopeDecodeError]:
    """Open a mixed page once per domain; retain damage in its input slot."""
    _check_workspace(workspace_id)
    opened: list[Any] = [None] * len(values)
    groups: dict[str, list[tuple[int, tuple[dict[str, str], bytes]]]] = {}
    for index, (stored, column) in enumerate(values):
        try:
            if len(bytes(stored)) > column.max_stored_bytes:
                raise EnvelopeDecodeError("stored envelope exceeds column bound")
            parsed = _parse_envelope(stored)
            if isinstance(parsed, bytes):
                _plaintext_read(column.domain)
                opened[index] = _decode_frame(
                    parsed,
                    text=isinstance(column, EnvelopedText),
                    max_stored_bytes=column.max_stored_bytes,
                    max_decoded_bytes=_decoded_limit(column),
                )
            else:
                groups.setdefault(column.domain, []).append((index, parsed))
        except EnvelopeDecodeError as exc:
            opened[index] = exc
    for domain, entries in groups.items():
        cipher = get_envelope_cipher(domain=domain)
        if cipher is None:
            raise EnvelopeCipherUnavailableError(
                "no envelope cipher is configured for this domain"
            )
        batch = getattr(cipher, "decrypt_many", None)
        frames: list[bytes | EnvelopeDecodeError]
        try:
            if batch is not None:
                frames = batch(workspace_id, [item for _, item in entries])
            else:
                frames = []
                for _, item in entries:
                    try:
                        frames.append(cipher.decrypt(*item))
                    except EnvelopeDecodeError as exc:
                        frames.append(exc)
            if len(frames) != len(entries) or any(
                not isinstance(frame, bytes | EnvelopeDecodeError) for frame in frames
            ):
                raise ValueError("invalid cipher batch result")
        except EnvelopeWorkspaceError:
            raise
        except Exception as exc:
            raise EnvelopeCipherUnavailableError("batch envelope decryption unavailable") from exc
        for (index, _), frame in zip(entries, frames, strict=True):
            column = values[index][1]
            try:
                opened[index] = (
                    frame
                    if isinstance(frame, EnvelopeDecodeError)
                    else _decode_frame(
                        frame,
                        text=isinstance(column, EnvelopedText),
                        max_stored_bytes=column.max_stored_bytes,
                        max_decoded_bytes=_decoded_limit(column),
                    )
                )
            except EnvelopeDecodeError as exc:
                opened[index] = exc
    return opened


def seal_envelopes(
    workspace_id: int, values: Sequence[Any], *, max_stored_bytes: int, domain: str
) -> list[bytes]:
    """Seal a JSON batch with the same bounds as its column."""
    column = EnvelopedJSON(max_stored_bytes, domain=domain)
    return seal_envelope_values(workspace_id, [(value, column) for value in values])


def seal_text_envelopes(
    workspace_id: int, values: Sequence[str], *, max_stored_bytes: int, domain: str
) -> list[bytes]:
    """Seal a text batch with the same bounds as its column."""
    column = EnvelopedText(max_stored_bytes, domain=domain)
    return seal_envelope_values(workspace_id, [(value, column) for value in values])


def _require_readable(values: list[Any]) -> list[Any]:
    for value in values:
        if isinstance(value, EnvelopeDecodeError):
            raise value
    return values


def open_envelopes(
    workspace_id: int, stored: Sequence[bytes | memoryview], *, max_stored_bytes: int, domain: str
) -> list[Any]:
    """Open a JSON batch, failing the page if any item is damaged."""
    return _require_readable(
        open_json_envelope_page(
            workspace_id, stored, max_stored_bytes=max_stored_bytes, domain=domain
        )
    )


def open_json_envelope_page(
    workspace_id: int,
    stored: Sequence[bytes | memoryview],
    *,
    max_stored_bytes: int,
    domain: str,
    max_decoded_bytes: int | None = None,
) -> list[Any | EnvelopeDecodeError]:
    """Open JSON values, retaining per-item damage for readers that skip it."""
    column = EnvelopedJSON(max_stored_bytes, domain=domain, max_decoded_bytes=max_decoded_bytes)
    return open_envelope_values(workspace_id, [(value, column) for value in stored])


def open_text_envelopes(
    workspace_id: int, stored: Sequence[bytes | memoryview], *, max_stored_bytes: int, domain: str
) -> list[str]:
    """Open a text batch, failing the page if any item is damaged."""
    column = EnvelopedText(max_stored_bytes, domain=domain)
    return _require_readable(
        open_envelope_values(workspace_id, [(value, column) for value in stored])
    )


class EnvelopedJSON(BoundedBinary):
    """A JSON value stored in a bounded binary column as an envelope.

    :param max_stored_bytes: Most bytes the envelope may take, metadata and
        ciphertext included. A larger value raises ``ValueError`` on write.
    """

    cache_ok = True

    def __init__(
        self,
        max_stored_bytes: int,
        domain: str = DEFAULT_ENVELOPE_DOMAIN,
        max_decoded_bytes: int | None = None,
    ) -> None:
        super().__init__(max_stored_bytes)
        # SQLAlchemy's type cache key reads constructor arguments by name, so
        # two differently bounded columns must not share one bind processor.
        self.max_stored_bytes = max_stored_bytes
        self.domain = domain
        self.max_decoded_bytes = max_decoded_bytes

    def process_bind_param(self, value: Any, dialect: Dialect) -> bytes | None:
        return (
            None
            if value is None
            else super().process_bind_param(seal(value, domain=self.domain), dialect)
        )

    def process_result_value(self, value: bytes | memoryview | None, dialect: Dialect) -> Any:
        del dialect
        return (
            None
            if value is None
            else open_envelope(value, domain=self.domain, max_decoded_bytes=self.max_decoded_bytes)
        )


class EnvelopedText(BoundedBinary):
    """Text stored in a bounded binary column as an envelope.

    Both the envelope and the text it holds are limited to *max_stored_bytes*,
    and reads decompress at most that much, so every value written can be read
    back and a corrupt frame cannot allocate past the column's size.

    :param max_stored_bytes: Most bytes the envelope may take, and most UTF-8
        bytes of text, e.g. ``16_383``. A larger value raises ``ValueError`` on
        write.
    """

    cache_ok = True

    def __init__(self, max_stored_bytes: int, domain: str = DEFAULT_ENVELOPE_DOMAIN) -> None:
        super().__init__(max_stored_bytes)
        # See EnvelopedJSON: the type cache key reads this argument by name.
        self.max_stored_bytes = max_stored_bytes
        self.domain = domain

    def process_bind_param(self, value: Any, dialect: Dialect) -> bytes | None:
        if value is None:
            return None
        # Text that compresses well could fit the column yet be refused on read.
        if len(value.encode("utf-8")) > self.max_stored_bytes:
            raise ValueError(f"text exceeds {self.max_stored_bytes} bytes")
        return super().process_bind_param(seal_text(value, domain=self.domain), dialect)

    def process_result_value(self, value: bytes | memoryview | None, dialect: Dialect) -> Any:
        del dialect
        return (
            None
            if value is None
            else open_text(value, max_decoded_bytes=self.max_stored_bytes, domain=self.domain)
        )
