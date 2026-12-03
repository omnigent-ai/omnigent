"""How Factory stores the session ids it keeps.

Factory's session-id columns hold 16 bytes, written as 32 hex characters. A
deployment whose session ids aren't uuids supplies a :class:`SessionIdCodec` that
maps each of its ids to 16 bytes and back without loss; the default reads uuids.
Agent, project and ticket ids stay uuids. Every Factory store that keeps a session
id takes the codec when it's built, and nothing else in Factory parses one.
"""

from __future__ import annotations

from typing import Protocol

from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes


class SessionIdCodec(Protocol):
    """Maps a deployment's session ids to their stored form and back."""

    def to_stored(self, session_id: str | None) -> str | None:
        """The 32-hex stored form of *session_id*, or ``None`` when it isn't a session id."""
        ...

    def to_public(self, stored: str) -> str:
        """The session id a stored value holds."""
        ...


class _UuidSessionIds:
    """Session ids that are uuids, in any spelling, stored as their bare hex."""

    def to_stored(self, session_id: str | None) -> str | None:
        if not session_id:
            return None
        try:
            decoded = uuid_to_bytes(session_id)
            return decoded.hex() if len(decoded) == 16 else None
        except InvalidUuidError:
            return None

    def to_public(self, stored: str) -> str:
        return stored


#: The default: session ids are uuids.
UUID_SESSION_IDS: SessionIdCodec = _UuidSessionIds()


def public_session_id(codec: SessionIdCodec, stored: str | None) -> str | None:
    """*stored* as a session id, or ``None`` when none is stored."""
    return codec.to_public(stored) if stored is not None else None
