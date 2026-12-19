"""Bounded, private receipts for Factory inputs whose item may later disappear."""

import base64
import hashlib
import json
import struct

from omnigent.entities.conversation import ConversationItem, MessageData, NewConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.session_recovery import RECOVERY_LABEL_PREFIX

RECEIPT_LABEL_PREFIX = RECOVERY_LABEL_PREFIX + "factory_receipts."
# Five receipts fit one label; the fixed mapping caps a busy session at 5,120 entries.
RECEIPT_BUCKETS = 1024
RECEIPT_MAX_AGE = 24 * 60 * 60
# Allow immediate turns and 8 KiB digests while bounding duplicate comparisons.
DELIVERY_TEXT_MAX_CHARS = 64 * 1024
DELIVERY_AUTHOR_MAX_CHARS = 256
_ENTRY = struct.Struct(">16s16sI")


class FactoryDeliveryRefused(OmnigentError):
    """A verified pre-save refusal, distinct from an ambiguous conflict."""

    def __init__(self) -> None:
        super().__init__(
            "This delivery id already belongs to a different message",
            code=ErrorCode.INVALID_INPUT,
        )


class FactoryDeliveryDeferred(OmnigentError):
    """Capacity is unavailable; only the next outbox pass may retry."""

    def __init__(self) -> None:
        super().__init__(
            "Factory delivery receipt bucket is full; retry later", code=ErrorCode.CONFLICT
        )


def delivery_fingerprint(item: NewConversationItem | ConversationItem) -> bytes:
    """Compare the author and message, independent of dispatch bookkeeping."""
    data = item.data
    payload = (
        [item.created_by, data.role, data.content]
        if isinstance(data, MessageData)
        else [item.created_by, item.type, data.model_dump(mode="json")]
    )
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).digest()[:16]


def delivery_matches(saved: ConversationItem, candidate: NewConversationItem) -> bool:
    """Compare only a bounded plain-text turn, without serializing stored content."""
    if saved.type != candidate.type or not isinstance(saved.data, MessageData):
        return False
    expected = candidate.data
    if not isinstance(expected, MessageData) or saved.data.role != expected.role:
        return False
    author, expected_author = saved.created_by, candidate.created_by
    if expected_author is None:
        if author is not None:
            return False
    elif (
        len(expected_author) > DELIVERY_AUTHOR_MAX_CHARS
        or author is None
        or len(author) != len(expected_author)
        or author != expected_author
    ):
        return False
    if len(saved.data.content) != 1 or len(expected.content) != 1:
        return False
    block, expected_block = saved.data.content[0], expected.content[0]
    if len(block) != 2 or len(expected_block) != 2:
        return False
    text, expected_text = block.get("text"), expected_block.get("text")
    return (
        expected_block.get("type") == "input_text"
        and block.get("type") == "input_text"
        and isinstance(text, str)
        and isinstance(expected_text, str)
        and len(expected_text) <= DELIVERY_TEXT_MAX_CHARS
        and len(text) == len(expected_text)
        and text == expected_text
    )


def receipt_bucket(delivery_id: str) -> str:
    """Map an input id to one bounded primary-key read, without a prefix scan."""
    bucket = int.from_bytes(hashlib.sha256(delivery_id.encode()).digest()[:4]) % RECEIPT_BUCKETS
    return f"{RECEIPT_LABEL_PREFIX}{bucket:03x}"


def receipt_exists(value: str | None, delivery_id: str, fingerprint: bytes | None = None) -> bool:
    """Whether the bounded bucket still proves that this input was saved."""
    if not value:
        return False
    token = hashlib.sha256(delivery_id.encode()).digest()[:16]
    entries = _ENTRY.iter_unpack(base64.b64decode(value, validate=True))
    for saved_id, saved_fingerprint, _ in entries:
        if saved_id == token:
            if fingerprint is not None and fingerprint != saved_fingerprint:
                raise FactoryDeliveryRefused()
            return True
    return False


def reserve_receipt(
    value: str | None, delivery_id: str, fingerprint: bytes, now: int, max_length: int
) -> tuple[str, int | None]:
    """Reserve once, returning the original save time for a verified retry.

    Full buckets defer the append to the outbox's next pass. No item is saved
    without its receipt, so subsequent removal requires no extra database work.
    """
    raw = base64.b64decode(value, validate=True) if value else b""
    entries = list(_ENTRY.iter_unpack(raw))
    token = hashlib.sha256(delivery_id.encode()).digest()[:16]
    for saved_id, saved_fingerprint, saved_at in entries:
        if saved_id == token:
            if saved_fingerprint != fingerprint:
                raise FactoryDeliveryRefused()
            return value or "", saved_at
    retained = b"".join(
        _ENTRY.pack(*entry) for entry in entries if entry[2] > now - RECEIPT_MAX_AGE
    )
    encoded = base64.b64encode(retained + _ENTRY.pack(token, fingerprint, now)).decode("ascii")
    if len(encoded) > max_length:
        raise FactoryDeliveryDeferred()
    return encoded, None
