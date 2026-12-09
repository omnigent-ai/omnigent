"""Server-owned acceptance for the web session Board.

The Board treats a session as accepted while its acceptance label carries a
stamp newer than the session's ``updated_at``. Every write stores a fresh
:func:`~omnigent.stores.conversation_store.board_acceptance_value`, so a
client can tell a lagging read of a label from a later write. The client sends the
:func:`~omnigent.stores.conversation_store.board_revision` it reviewed (from
the session list); the store writes the label only if that revision is still
current, under the conversation's write lock. Every store write that later
advances ``updated_at`` reopens the label in its own transaction, so later
activity reopens the work whatever timestamp its writer sampled. Accepting needs
``session_board`` on for the viewer, and activity reopens only while it may be on
for anyone. An acceptance left while it was off still reads as reopened once
``updated_at`` reaches its stamp, except for activity in the accepted second.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.stores.conversation_store import (
    BOARD_ACCEPTED_LABEL_KEY,
    board_acceptance_value,
)

if TYPE_CHECKING:
    from omnigent.stores.conversation_store import ConversationStore

_CHANGED_MESSAGE = "The session changed since you reviewed it. Review it again before accepting."

__all__ = [
    "BOARD_ACCEPTED_LABEL_KEY",
    "BoardAcceptance",
    "drop_board_acceptance_seed",
    "resolve_board_acceptance",
    "write_board_acceptance",
]


@dataclass(frozen=True)
class BoardAcceptance:
    """A validated Accept (``reviewed_revision`` set) or Reopen (``None``)."""

    reviewed_revision: str | None


def drop_board_acceptance_seed(labels: dict[str, str] | None) -> None:
    """
    Discard an acceptance label from a new session's labels, in place.

    Native replacement sessions copy their predecessor's labels, which may
    carry an acceptance; a new session has had no review, so it starts open.

    :param labels: Client-supplied labels for a new session, or ``None``.
    """
    if labels:
        labels.pop(BOARD_ACCEPTED_LABEL_KEY, None)


def resolve_board_acceptance(requested: str) -> BoardAcceptance:
    """
    Read a client's acceptance label value as an Accept or a Reopen.

    The review itself is checked only by :func:`write_board_acceptance`, under
    the session's write lock.

    :param requested: The ``board_revision`` the user reviewed, e.g.
        ``"3f2a9c0d81b4e6f7"``, or ``""`` to reopen.
    :returns: The acceptance to write.
    """
    return BoardAcceptance(reviewed_revision=requested or None)


async def write_board_acceptance(
    conversation_store: ConversationStore,
    session_id: str,
    acceptance: BoardAcceptance,
) -> None:
    """
    Store a resolved acceptance, re-checking the review inside the write.

    :param conversation_store: Store to write through.
    :param session_id: Session being accepted or reopened.
    :param acceptance: The value from :func:`resolve_board_acceptance`.
    :raises OmnigentError: 409 when the session changed after the reviewed
        revision, or is gone; the PATCH route has already answered 404 for a
        missing session.
    """
    if acceptance.reviewed_revision is None:
        await asyncio.to_thread(
            conversation_store.set_labels,
            session_id,
            {BOARD_ACCEPTED_LABEL_KEY: board_acceptance_value(None)},
        )
        return
    stamp = await asyncio.to_thread(
        conversation_store.accept_board_review, session_id, acceptance.reviewed_revision
    )
    if stamp is None:
        raise OmnigentError(_CHANGED_MESSAGE, code=ErrorCode.CONFLICT)
