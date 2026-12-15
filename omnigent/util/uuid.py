"""Canonical UUID normalization shared by clients and database columns."""

from __future__ import annotations

import os
import random
import uuid

# Hex length of a bare uuid4 id, the canonical Python-side form.
_UUID_HEX_LEN = 32

# Accept historical prefixes so old URLs and clients keep resolving; reject
# unknown prefixes so a different ID type cannot silently become a UUID.
_LEGACY_ID_PREFIXES = frozenset(
    {
        "ag",
        "conv",
        "host",
        "pol",
        "file",
        "cmt",
        # conversation-item per-type prefixes
        "msg",
        "fc",
        "fco",
        "err",
        "rs",
        "cmp",
        "nt",
        "rse",
        "sc",
        "tc",
        "rd",
        # runner-internal conversation binding
        "agy_conv",
    }
)


# A generator nothing else can reseed, seeded once here. uuid4() would read
# os.urandom for every id; that call gives up the interpreter lock, so a busy
# server's thread (often the event loop) waits to get it back.
_NONSECRET_RANDOM = random.Random()
if hasattr(os, "register_at_fork"):
    # A forked child would otherwise repeat its parent's ids.
    os.register_at_fork(after_in_child=_NONSECRET_RANDOM.seed)


def nonsecret_uuid4_hex() -> str:
    """Return a random version 4 UUID in bare hex, for ids that only have to be unique.

    Not for tokens or anything a caller must not be able to guess: the bits come
    from a seeded generator, not from the operating system.

    :returns: Bare 32-char hex, e.g. ``"3f2c9a1e5b7d4c8a9e0f1a2b3c4d5e6f"``.
    """
    return uuid.UUID(int=_NONSECRET_RANDOM.getrandbits(128), version=4).hex


class InvalidUuidError(ValueError):
    """An id string could not be normalised to a 32-char hex uuid.

    Subclasses ``ValueError`` so existing ``except ValueError`` sites keep
    working.
    """


def uuid_to_bytes(value: str | uuid.UUID) -> bytes:
    """Normalise a supported UUID spelling to its 16 raw bytes.

    Accepts, reducing them all to the same 16 bytes: a :class:`uuid.UUID`
    object; the bare 32-char hex form (what generators emit); the dashed
    canonical uuid (``str(uuid4())``); and a legacy id carrying one of the
    known :data:`_LEGACY_ID_PREFIXES` (``conv_<hex>``, ``ag_<hex>``, …) — so
    old bookmarked URLs, pasted ids, and pre-migration clients keep resolving.
    Anything else — a truncated id, non-hex text, an unknown prefix — fails
    loud rather than silently storing the wrong bytes.

    :param value: A ``uuid.UUID``, or a 32-char hex uuid optionally dashed or
        legacy-prefixed.
    :returns: The 16-byte big-endian value.
    :raises InvalidUuidError: If *value* is not a 32-char hex uuid.
    """
    if isinstance(value, uuid.UUID):
        return value.bytes
    normalized = value.replace("-", "")
    if "_" in normalized:
        prefix, _, tail = normalized.rpartition("_")
        if prefix in _LEGACY_ID_PREFIXES and len(tail) == _UUID_HEX_LEN:
            normalized = tail
    if len(normalized) != _UUID_HEX_LEN:
        raise InvalidUuidError(f"expected a 32-char hex uuid, got {value!r}")
    try:
        return bytes.fromhex(normalized)
    except ValueError as exc:
        raise InvalidUuidError(f"invalid hex uuid: {value!r}") from exc


def parse_uuid(value: str | None) -> str | None:
    """The bare hex form of a uuid in any accepted spelling, or ``None`` if *value* isn't one."""
    if not value:
        return None
    try:
        decoded = uuid_to_bytes(value)
        return decoded.hex() if len(decoded) == 16 else None
    except InvalidUuidError:
        return None


def normalize_uuid(value: str | None) -> str | None:
    """Return the bare 32-char hex form of *value*, or *value* unchanged.

    The forgiving companion to :func:`uuid_to_bytes` for **Python-side** id
    comparisons (e.g. a store's scope check against an ORM attribute, which
    always reads back bare hex). A legacy-prefixed or dashed input normalises
    to bare hex; a malformed input is returned as-is so the comparison simply
    mismatches — preserving the pre-migration "unknown id = not found"
    behaviour instead of raising. ``None`` passes through.

    :param value: Any caller-supplied id string, or ``None``.
    :returns: The bare 32-char hex form, or *value* verbatim if not a uuid.
    """
    if value is None:
        return None
    try:
        return uuid_to_bytes(value).hex()
    except InvalidUuidError:
        return value
