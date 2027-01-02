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
import posixpath
import time
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any, Final, Protocol

from omnigent_client import OmnigentError

if TYPE_CHECKING:
    from omnigent_client import OmnigentClient

#: Items loaded per page of history.
HISTORY_PAGE_SIZE: Final[int] = 200
#: Sessions listed per ``listSessions`` call.
SESSION_LIST_LIMIT: Final[int] = 100
#: Entries read per page of a host directory.
DIRECTORY_PAGE_SIZE: Final[int] = 1000
#: Most entries one ``resourceList`` returns; a folder picker needs no more.
DIRECTORY_ENTRY_LIMIT: Final[int] = 5000


@dataclasses.dataclass(frozen=True)
class ModelOption:
    """A model an agent's harness can run, for the client's model picker.

    :param model_id: Id to pass as a session's model override, e.g. ``"opus"``.
    :param name: Display name, e.g. ``"Opus"``.
    """

    model_id: str
    name: str


class PathNotFoundError(Exception):
    """The folder or file does not exist on the host, or there is no host."""


class PathDeniedError(Exception):
    """The user may not browse that host."""


@dataclasses.dataclass(frozen=True)
class DirectoryEntry:
    """An entry of a directory on the user's host.

    :param name: Base name, e.g. ``"src"``.
    :param type: ``"directory"`` or ``"file"``. Other kinds report ``"file"``.
    :param size: Size in bytes of a regular file, else ``None``.
    :param modified_at: Last modification, Unix epoch seconds, when known.
    """

    name: str
    type: str
    size: int | None = None
    modified_at: int | None = None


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

    async def default_directory(self) -> str | None:
        """Return the host's home folder, where folder browsing starts, if known."""
        ...

    async def model_options(self, harness: str) -> list[ModelOption]:
        """List the models *harness* can run on the user's host; empty when unknown."""
        ...

    async def set_model(self, session_id: str, model: str | None, *, silent: bool = False) -> None:
        """Set the session's model override; ``None`` goes back to the agent default.

        :param silent: Don't add a ``[System: model changed ...]`` note.
        """
        ...

    async def set_archived(self, session_id: str, archived: bool) -> None:
        """Archive or unarchive the session."""
        ...

    async def set_read(self, session_id: str, *, read: bool, updated_at: int | None) -> None:
        """Mark the session read or unread for the user.

        :param updated_at: The session's last change, Unix seconds; marking
            unread sets "last seen" just before it.
        """
        ...

    async def list_directory(self, path: str) -> list[DirectoryEntry]:
        """List a folder on the user's host.

        :raises PathNotFoundError: If it does not exist or there is no host.
        :raises PathDeniedError: If the user may not browse the host.
        """
        ...

    async def stat_path(self, path: str) -> DirectoryEntry:
        """Describe a file or folder on the user's host.

        :raises PathNotFoundError: If it does not exist or there is no host.
        :raises PathDeniedError: If the user may not browse the host.
        """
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


def _parent(path: str) -> str:
    """Return the folder that holds *path*, for POSIX and Windows host paths.

    :param path: e.g. ``"/Users/dev/project"`` or ``"C:\\Users\\dev"``.
    :returns: e.g. ``"/Users/dev"`` or ``"C:\\Users"``.
    """
    separator = "\\" if "\\" in path and "/" not in path else "/"
    trimmed = path.rstrip(separator)
    head, _, _ = trimmed.rpartition(separator)
    if not head:
        return separator
    if separator == "\\" and head.endswith(":"):
        return head + separator
    return head


def _path_error(error: OmnigentError, path: str) -> Exception:
    """Map a host filesystem API error to a path error."""
    if error.status_code == 403:
        return PathDeniedError(f"Not allowed to browse {path}")
    if error.status_code in (400, 404, 409):
        return PathNotFoundError(f"{path} does not exist on the host")
    return error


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
        self._host_id: str | None = None
        self._models: dict[str, list[ModelOption]] = {}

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
        host_id = await self._launch_host()
        if host_id is not None and workspace is None:
            raise ValueError("Open a folder first: a new session needs a working directory")
        session = await self._client.sessions.create_from_agent_id(
            agent_id, labels=labels, host_id=host_id, workspace=workspace
        )
        return _row_dict(session)

    async def _launch_host(self) -> str | None:
        """Return the user's first launchable host, the one new sessions run on."""
        if self._host_id is None:
            hosts = await self._client.sessions.list_launch_hosts()
            self._host_id = next((host.host_id for host in hosts if host.launchable), None)
        return self._host_id

    async def default_directory(self) -> str | None:
        """Return the home folder of the user's host, or ``None`` without one."""
        host_id = await self._launch_host()
        if host_id is None:
            return None
        page = await self._client.sessions.list_host_directory(host_id, "~", limit=1)
        if not page.entries:
            return None
        # The host expands ``~`` and returns absolute entry paths.
        return _parent(page.entries[0].path)

    async def model_options(self, harness: str) -> list[ModelOption]:
        """List *harness*'s models on the user's host, cached per connection."""
        if harness in self._models:
            return self._models[harness]
        host_id = await self._launch_host()
        if host_id is None:
            return []
        try:
            rows = await self._client.sessions.list_host_model_options(host_id, harness)
        except OmnigentError:
            # Hosts that can't list this harness's models (409) leave the
            # picker at the agent default.
            rows = []
        options: list[ModelOption] = []
        for row in rows:
            model_id = row.get("id")
            if not isinstance(model_id, str) or not model_id:
                continue
            name = row.get("displayName")
            options.append(
                ModelOption(
                    model_id=model_id, name=name if isinstance(name, str) and name else model_id
                )
            )
        self._models[harness] = options
        return options

    async def set_model(self, session_id: str, model: str | None, *, silent: bool = False) -> None:
        """Set or clear the session's model override."""
        await self._client.sessions.set_model_override(
            session_id, model_override=model, silent=silent
        )

    async def set_archived(self, session_id: str, archived: bool) -> None:
        """Archive or unarchive the session (owner only)."""
        await self._client.sessions.set_archived(session_id, archived=archived)

    async def set_read(self, session_id: str, *, read: bool, updated_at: int | None) -> None:
        """Record the user's read state the way the web UI does."""
        if read:
            await self._client.sessions.set_read_state(
                session_id, last_seen=int(time.time()), unread=False
            )
        else:
            last_seen = (updated_at or int(time.time())) - 1
            await self._client.sessions.set_read_state(
                session_id, last_seen=last_seen, unread=True
            )

    async def list_directory(self, path: str) -> list[DirectoryEntry]:
        """List a folder on the user's host, up to :data:`DIRECTORY_ENTRY_LIMIT` entries."""
        host_id = await self._launch_host()
        if host_id is None:
            raise PathNotFoundError("No Omnigent host is connected")
        entries: list[DirectoryEntry] = []
        after: str | None = None
        while len(entries) < DIRECTORY_ENTRY_LIMIT:
            try:
                page = await self._client.sessions.list_host_directory(
                    host_id, path, limit=DIRECTORY_PAGE_SIZE, after=after
                )
            except OmnigentError as error:
                raise _path_error(error, path) from error
            entries.extend(
                DirectoryEntry(
                    name=entry.name,
                    type="directory" if entry.type == "directory" else "file",
                    size=entry.bytes,
                    modified_at=entry.modified_at,
                )
                for entry in page.entries
            )
            if not page.has_more or not page.entries:
                break
            after = page.entries[-1].path
        return entries[:DIRECTORY_ENTRY_LIMIT]

    async def stat_path(self, path: str) -> DirectoryEntry:
        """Describe *path*: a folder if it lists, else its entry in its parent."""
        try:
            await self.list_directory(path)
        except PathNotFoundError:
            pass
        else:
            return DirectoryEntry(name=posixpath.basename(path.rstrip("/")), type="directory")
        name = posixpath.basename(path.rstrip("/"))
        for entry in await self.list_directory(_parent(path)):
            if entry.name == name:
                return entry
        raise PathNotFoundError(f"{path} does not exist on the host")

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
