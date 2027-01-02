"""An in-memory session backend and a frame recorder for AHP tests."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

from omnigent.ahp.backend import (
    AgentEntry,
    DirectoryEntry,
    ItemPage,
    ModelOption,
    PathDeniedError,
    PathNotFoundError,
)
from omnigent.ahp.connection import AhpConnection
from tests._helpers.polling import poll_until_async


class FakeBackend:
    """Sessions held in memory; tests push stream events with :meth:`publish`."""

    def __init__(self) -> None:
        self.agents = [AgentEntry(agent_id="ag_coder", name="coder", harness="claude-native")]
        self.sessions: dict[str, dict[str, Any]] = {}
        self.items: dict[str, list[dict[str, Any]]] = {}
        self.sent: list[tuple[str, str]] = []
        self.interrupted: list[str] = []
        self.resolved: list[tuple[str, str, str]] = []
        self.created: list[tuple[str, dict[str, str], str | None]] = []
        self.closed = False
        #: The host's home folder and its folders, as ``path -> entries``.
        self.home = "/Users/dev"
        self.folders: dict[str, list[DirectoryEntry]] = {
            "/Users/dev": [
                DirectoryEntry(name="My Project", type="directory"),
                DirectoryEntry(name="notes.txt", type="file", size=12, modified_at=1767225600),
            ],
            "/Users/dev/My Project": [],
        }
        self.denied: set[str] = set()
        self.models = {"claude-native": [ModelOption(model_id="opus", name="Opus")]}
        self.model_changes: list[tuple[str, str | None]] = []
        self.silent_model_changes: list[bool] = []
        self.archived: list[tuple[str, bool]] = []
        self.read: list[tuple[str, bool]] = []
        self.create_error: Exception | None = None
        self._streams: dict[str, list[asyncio.Queue[dict[str, Any]]]] = {}

    def add_session(
        self,
        session_id: str,
        *,
        title: str = "Fix the build",
        status: str = "idle",
        items: list[dict[str, Any]] | None = None,
        pending_elicitations: list[dict[str, Any]] | None = None,
        labels: dict[str, str] | None = None,
        workspace: str | None = None,
    ) -> None:
        self.sessions[session_id] = {
            "id": session_id,
            "agent_id": "ag_coder",
            "title": title,
            "status": status,
            "created_at": 1767225600,
            "updated_at": 1767225600,
            "labels": labels or {},
            "pending_elicitations": pending_elicitations or [],
            "workspace": workspace,
        }
        self.items[session_id] = items or []

    def stream_count(self, session_id: str) -> int:
        return len(self._streams.get(session_id, []))

    def publish(self, session_id: str, event: dict[str, Any]) -> None:
        for queue in self._streams.get(session_id, []):
            queue.put_nowait(event)

    async def list_agents(self) -> list[AgentEntry]:
        return list(self.agents)

    async def list_sessions(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.sessions.values()]

    async def get_session(self, session_id: str) -> dict[str, Any]:
        if session_id not in self.sessions:
            raise KeyError(session_id)
        return dict(self.sessions[session_id])

    async def items_before(self, session_id: str, cursor: str | None) -> ItemPage:
        return ItemPage(items=list(self.items[session_id]), older_cursor=None)

    async def create_session(
        self, agent_id: str, *, labels: dict[str, str], workspace: str | None
    ) -> dict[str, Any]:
        if self.create_error is not None:
            raise self.create_error
        session_id = f"conv_new{len(self.created)}"
        self.created.append((agent_id, labels, workspace))
        self.add_session(session_id, title="New session", labels=labels, workspace=workspace)
        return dict(self.sessions[session_id])

    async def default_directory(self) -> str | None:
        return self.home

    async def model_options(self, harness: str) -> list[ModelOption]:
        return list(self.models.get(harness, []))

    async def set_model(self, session_id: str, model: str | None, *, silent: bool = False) -> None:
        self.model_changes.append((session_id, model))
        self.silent_model_changes.append(silent)
        self.sessions[session_id]["model_override"] = model

    async def set_archived(self, session_id: str, archived: bool) -> None:
        self.archived.append((session_id, archived))
        self.sessions[session_id]["archived"] = archived

    async def set_read(self, session_id: str, *, read: bool, updated_at: int | None) -> None:
        self.read.append((session_id, read))

    async def list_directory(self, path: str) -> list[DirectoryEntry]:
        if path in self.denied:
            raise PathDeniedError(f"Not allowed to browse {path}")
        if path not in self.folders:
            raise PathNotFoundError(f"{path} is not available on the host")
        return list(self.folders[path])

    async def stat_path(self, path: str) -> DirectoryEntry:
        if path in self.folders:
            return DirectoryEntry(name=path.rsplit("/", 1)[-1], type="directory")
        parent, _, name = path.rpartition("/")
        for entry in self.folders.get(parent, []):
            if entry.name == name:
                return entry
        raise PathNotFoundError(f"{path} does not exist")

    async def send_message(self, session_id: str, text: str) -> None:
        self.sent.append((session_id, text))

    async def interrupt(self, session_id: str) -> None:
        self.interrupted.append(session_id)

    async def resolve_elicitation(self, session_id: str, elicitation_id: str, action: str) -> None:
        self.resolved.append((session_id, elicitation_id, action))

    async def stream(
        self, session_id: str, *, opened: asyncio.Event
    ) -> AsyncIterator[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._streams.setdefault(session_id, []).append(queue)
        opened.set()
        try:
            while True:
                yield await queue.get()
        finally:
            self._streams[session_id].remove(queue)

    async def aclose(self) -> None:
        self.closed = True


class Client:
    """Drives an :class:`AhpConnection` the way a client would."""

    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []
        self._next_id = 0
        self._client_seq = 0

    async def send(self, message: dict[str, Any]) -> None:
        # Round-trip through JSON so tests see exactly what goes on the wire.
        self.frames.append(json.loads(json.dumps(message)))

    async def request(
        self, connection: AhpConnection, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        await connection.handle_text(
            json.dumps(
                {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}
            )
        )
        return await self.wait_for(lambda frame: frame.get("id") == request_id)

    async def dispatch(
        self, connection: AhpConnection, channel: str, action: dict[str, Any]
    ) -> int:
        self._client_seq += 1
        await connection.handle_text(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "dispatchAction",
                    "params": {
                        "channel": channel,
                        "clientSeq": self._client_seq,
                        "action": action,
                    },
                }
            )
        )
        return self._client_seq

    def actions(self, channel: str | None = None) -> list[dict[str, Any]]:
        return [
            frame["params"]
            for frame in self.frames
            if frame.get("method") == "action"
            and (channel is None or frame["params"]["channel"] == channel)
        ]

    def action_types(self, channel: str) -> list[str]:
        return [envelope["action"]["type"] for envelope in self.actions(channel)]

    def find(self, predicate: Callable[[dict[str, Any]], bool]) -> dict[str, Any] | None:
        return next((frame for frame in self.frames if predicate(frame)), None)

    async def wait_for(
        self, predicate: Callable[[dict[str, Any]], bool], timeout: float = 5.0
    ) -> dict[str, Any]:
        await poll_until_async(lambda: self.find(predicate) is not None, timeout_s=timeout)
        frame = self.find(predicate)
        assert frame is not None
        return frame

    async def wait_for_action(self, channel: str, action_type: str) -> dict[str, Any]:
        frame = await self.wait_for(
            lambda frame: (
                frame.get("method") == "action"
                and frame["params"]["channel"] == channel
                and frame["params"]["action"]["type"] == action_type
            )
        )
        return frame["params"]
