"""Share compact expiry accounting between saved inputs and notification outboxes."""

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from omnigent.stores.conversation_store import ConversationStore

EXPIRED_AUTOMATIC_LABEL = "omnigent.recovery.expired_automatic"


class ExpiredWindow(BaseModel):
    """Short storage keys keep two windows within a conversation label's size bound."""

    since: int = Field(default=0, alias="s")
    count: int = Field(default=0, alias="c")
    trigger: str = Field(default="", alias="t")
    last: str = Field(default="", alias="l")


class CatchUp(ExpiredWindow):
    at: int = Field(default=0, alias="a")


class ExpiredAutomatic(ExpiredWindow):
    pending: CatchUp | None = Field(default=None, alias="p")


def record_expired_automatic(
    store: "ConversationStore", session_id: str, *, trigger: str, since: int
) -> None:
    """Count an outbox input that expired before it was saved."""
    store.record_automatic_expiry(session_id, trigger=trigger, since=since)
