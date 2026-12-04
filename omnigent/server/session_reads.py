"""One request's session reads, shared by the checks that request runs.

An agent's write passes several guards that each look up its calling session: the
Slack-responder refusal, the private-source check and the ticket routes' own scope
check. Within one request they now read each session once.
"""

from __future__ import annotations

from typing import Protocol

from starlette.requests import Request

from omnigent.entities.conversation import Conversation
from omnigent.util.uuid import normalize_uuid

_STATE_KEY = "session_reads"


class SessionReader(Protocol):
    """What a check that only reads sessions needs from the conversation store."""

    def get_conversation(self, conversation_id: str) -> Conversation | None: ...


class RequestSessionReads:
    """Reads each session at most once for one request; misses are remembered too."""

    def __init__(self, conversations: SessionReader) -> None:
        self._conversations = conversations
        self._read: dict[str, Conversation | None] = {}

    def get_conversation(self, conversation_id: str) -> Conversation | None:
        """The session as first read in this request, or ``None`` if it doesn't exist."""
        key = normalize_uuid(conversation_id)
        if key not in self._read:
            self._read[key] = self._conversations.get_conversation(conversation_id)
        return self._read[key]


def request_session_reads(request: Request, conversations: SessionReader) -> RequestSessionReads:
    """The request's shared session reads, started on first use."""
    reads = getattr(request.state, _STATE_KEY, None)
    if not isinstance(reads, RequestSessionReads):
        reads = RequestSessionReads(conversations)
        setattr(request.state, _STATE_KEY, reads)
    return reads
