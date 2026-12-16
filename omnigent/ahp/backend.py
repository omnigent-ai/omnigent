"""How an AHP connection reaches Omnigent sessions.

The AHP host never touches the session store or runner tunnels directly. It
calls the public session API as the authenticated user, through
:class:`omnigent_client.OmnigentClient`, whose transport sends each session
request to the replica that holds the session's host (see
:class:`omnigent.session_host.SessionRoutingTransport`). The same code
therefore serves a single-replica server and a host-sharded deployment, and it
is what a local bridge would use against a remote server.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any, Final, Protocol

if TYPE_CHECKING:
    from omnigent_client import OmnigentClient

#: Items loaded per page of history.
HISTORY_PAGE_SIZE: Final[int] = 200
#: Sessions listed per ``listSessions`` call.
SESSION_LIST_LIMIT: Final[int] = 100


@dataclasses.dataclass(frozen=True)
class AgentEntry:
    """An agent the user can start sessions with.

    :param agent_id: Omnigent agent id, used as the AHP provider, e.g. ``"ag_123"``.
    :param name: Display name, e.g. ``"coder"``.
    :param harness: Harness id, e.g. ``"claude-native"``; ``None`` when unknown.
    """

    agent_id: str
    name: str
    harness: str | None = None


@dataclasses.dataclass(frozen=True)
class ItemPage:
    """A page of session items, oldest first.

    :param items: Item dicts in chronological order.
    :param older_cursor: Pass to :meth:`SessionBackend.items_before` for the
        page before this one; ``None`` when this page reaches the start.
    """

    items: list[dict[str, Any]]
    older_cursor: str | None


class SessionBackend(Protocol):
    """The session operations an AHP connection needs, for one user."""

    async def list_agents(self) -> list[AgentEntry]:
        """List the agents the user can start sessions with."""
        ...

    async def list_sessions(self) -> list[dict[str, Any]]:
        """List the user's most recent top-level sessions as list-row dicts."""
        ...

    async def get_session(self, session_id: str) -> dict[str, Any]:
        """Return a session snapshot dict, including ``pending_elicitations``."""
        ...

    async def items_before(self, session_id: str, cursor: str | None) -> ItemPage:
        """Return the newest page of items older than *cursor* (newest page when ``None``)."""
        ...

    async def create_session(
        self, agent_id: str, *, labels: dict[str, str], workspace: str | None
    ) -> dict[str, Any]:
        """Create a session for *agent_id* in *workspace* and return its snapshot dict."""
        ...

    async def send_message(self, session_id: str, text: str) -> None:
        """Post a user message to the session."""
        ...

    async def interrupt(self, session_id: str) -> None:
        """Interrupt the session's running turn."""
        ...

    async def resolve_elicitation(self, session_id: str, elicitation_id: str, action: str) -> None:
        """Answer an approval prompt with ``accept``, ``decline`` or ``cancel``."""
        ...

    def stream(self, session_id: str, *, opened: asyncio.Event) -> AsyncIterator[dict[str, Any]]:
        """Live-tail the session's events as dicts; set *opened* once the stream is open."""
        ...

    async def aclose(self) -> None:
        """Release network resources."""
        ...


def _row_dict(row: object) -> dict[str, Any]:
    if dataclasses.is_dataclass(row) and not isinstance(row, type):
        return dataclasses.asdict(row)
    if isinstance(row, dict):
        return dict(row)
    raise TypeError(f"unexpected session row {type(row).__name__}")


class ClientSessionBackend:
    """:class:`SessionBackend` over the public session API.

    :param client: An SDK client authenticated as the connection's user. The
        backend owns it and closes it in :meth:`aclose`.
    """

    def __init__(self, client: OmnigentClient) -> None:
        self._client = client

    async def list_agents(self) -> list[AgentEntry]:
        """List registered agents, in catalog order."""
        entries = await self._client.sessions.list_registered_agents()
        return [
            AgentEntry(agent_id=entry.id, name=entry.name, harness=entry.harness)
            for entry in entries
        ]

    async def list_sessions(self) -> list[dict[str, Any]]:
        """List the user's own most recent top-level sessions, newest first.

        Sessions shared with the user, and every user's sessions for an
        admin, are left out: the client shows "my sessions".
        """
        rows = await self._client.sessions.list(
            limit=SESSION_LIST_LIMIT, kind="default", visibility="mine"
        )
        return [_row_dict(row) for row in rows if not row.parent_session_id]

    async def get_session(self, session_id: str) -> dict[str, Any]:
        """Return the session snapshot without items."""
        session = await self._client.sessions.get(session_id, include_items=False)
        return _row_dict(session)

    async def items_before(self, session_id: str, cursor: str | None) -> ItemPage:
        """Read one page of history, newest first on the wire, returned oldest first."""
        page = await self._client.sessions.list_items(
            session_id, limit=HISTORY_PAGE_SIZE, after=cursor, order="desc"
        )
        items = [item for item in reversed(page.data) if isinstance(item, dict)]
        return ItemPage(items=items, older_cursor=page.last_id if page.has_more else None)

    async def create_session(
        self, agent_id: str, *, labels: dict[str, str], workspace: str | None
    ) -> dict[str, Any]:
        """Create a session on the user's first launchable host.

        :param workspace: Absolute folder on that host the agent works in, e.g.
            ``"/Users/dev/project"``. A host launch needs one.
        :raises ValueError: When a host was found but no folder was given.
        """
        hosts = await self._client.sessions.list_launch_hosts()
        host_id = next((host.host_id for host in hosts if host.launchable), None)
        if host_id is not None and workspace is None:
            raise ValueError("Open a folder first: a new session needs a working directory")
        session = await self._client.sessions.create_from_agent_id(
            agent_id, labels=labels, host_id=host_id, workspace=workspace
        )
        return _row_dict(session)

    async def send_message(self, session_id: str, text: str) -> None:
        """Post a user message."""
        await self._client.sessions.post_event(
            session_id,
            {
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
            },
        )

    async def interrupt(self, session_id: str) -> None:
        """Interrupt the running turn."""
        await self._client.sessions.interrupt(session_id)

    async def resolve_elicitation(self, session_id: str, elicitation_id: str, action: str) -> None:
        """Answer an approval prompt."""
        await self._client.sessions.resolve_elicitation(
            session_id, elicitation_id, {"action": action}
        )

    async def stream(
        self, session_id: str, *, opened: asyncio.Event
    ) -> AsyncIterator[dict[str, Any]]:
        """Live-tail the session stream as JSON-mode dicts."""
        async for event in self._client.sessions.stream(session_id, opened=opened):
            yield event.model_dump(mode="json")

    async def aclose(self) -> None:
        """Close the SDK client."""
        await self._client.close()
