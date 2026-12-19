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


def receipt_bucket(delivery_id: str) -> str:
    """Map an input id to one bounded primary-key read, without a prefix scan."""
    bucket = int.from_bytes(hashlib.sha256(delivery_id.encode()).digest()[:4]) % RECEIPT_BUCKETS
    return f"{RECEIPT_LABEL_PREFIX}{bucket:03x}"


def receipt_exists(value: str | None, delivery_id: str) -> bool:
    """Whether the bounded bucket still proves that this input was saved."""
    if not value:
        return False
    token = hashlib.sha256(delivery_id.encode()).digest()[:16]
    entries = _ENTRY.iter_unpack(base64.b64decode(value, validate=True))
    return any(entry[0] == token for entry in entries)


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
