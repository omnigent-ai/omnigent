"""Share compact expiry accounting between saved inputs and notification outboxes."""

import logging
import re
import time
from functools import lru_cache
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, ValidationError

if TYPE_CHECKING:
    from omnigent.stores.conversation_store import ConversationStore

EXPIRED_AUTOMATIC_LABEL = "omnigent.recovery.expired_automatic"
_logger = logging.getLogger(__name__)


class ExpiredAutomatic(BaseModel):
    """A compact count of drops not yet reported in a catch-up note."""

    model_config = ConfigDict(extra="forbid", strict=True)

    since: int = Field(default=0, alias="s", ge=0)
    count: int = Field(default=0, alias="c", ge=0)
    trigger: str = Field(default="", alias="t", pattern=r"^(?:[0-9a-f]{32})?$")
    at: int = Field(default=0, alias="a", ge=0)
    previous: str = Field(default="", alias="p", pattern=r"^(?:[0-9a-f]{32})?$")


@lru_cache(maxsize=128)
def _parse_automatic_expiry(raw: str | None) -> ExpiredAutomatic:
    # DeliveryClaim requires completed to equal the single input's stable ID.
    if raw is None:
        return ExpiredAutomatic()
    if re.fullmatch(r"[0-9a-f]{32}", raw):
        return ExpiredAutomatic(t=raw, p=raw)
    try:
        return ExpiredAutomatic.model_validate_json(raw)
    except ValidationError:
        _logger.warning("Ignoring an invalid automatic update count")
        return ExpiredAutomatic()


def parse_automatic_expiry(raw: str | None) -> ExpiredAutomatic:
    """Read a ledger or completed note ID, logging repeated malformed values once."""
    return _parse_automatic_expiry(raw).model_copy()


def advance_expired_automatic(raw: str | None, *, trigger: str, since: int) -> str:
    """Return the ledger value after counting one more expired input over *raw*."""
    ledger = parse_automatic_expiry(raw)
    ledger.since = min(ledger.since, since) if ledger.count else since
    ledger.count += 1
    ledger.trigger = uuid5(NAMESPACE_URL, f"{ledger.trigger}:{trigger}").hex
    ledger.at = int(time.time())
    return ledger.model_dump_json(by_alias=True)


def record_expired_automatic(
    store: "ConversationStore", session_id: str, *, trigger: str, since: int
) -> None:
    """Count only after this caller wins the input deletion or outbox settlement."""
    while True:
        raw = store.get_automatic_expiry(session_id)
        value = advance_expired_automatic(raw, trigger=trigger, since=since)
        if store.replace_automatic_expiry(session_id, expected=raw, value=value):
            return
