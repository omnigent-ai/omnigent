"""In-process host <-> server harness for the local-session import tests.

Joins the real pieces the import crosses — the imports router, the
host-tunnel receive loop (``host_tunnel._receive_loop``), the ``HostRegistry``,
and the host daemon's ``HostProcess`` import handler — over in-memory queues
instead of a WebSocket, so wire compatibility between protocol generations can
be exercised directly. Persistence is the real SQLite store
(:class:`ImportTestStore`); only the transcript readers (patched per test) are
doubles.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import tempfile
import time
import types
import unittest
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, cast
from unittest import mock

import httpx
import sqlalchemy as sa
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from omnigent.db.db_models import SqlHost
from omnigent.db.utils import clear_engine_cache, get_or_create_engine
from omnigent.entities import Conversation, ConversationItem, MessageData, NewConversationItem
from omnigent.errors import OmnigentError
from omnigent.host.connect import HostProcess
from omnigent.host.frames import (
    HOST_CAPABILITIES,
    HostHelloFrame,
    HostImportLocalByIdFrame,
    HostImportLocalFrame,
    decode_host_frame,
)
from omnigent.host.identity import HostIdentity
from omnigent.server import feature_flags
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes import host_tunnel
from omnigent.server.routes import imports as imports_module
from omnigent.session_import import MAX_IMPORT_ITEMS
from omnigent.session_import.models import LocalSessionImport
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import Host, HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

HOST_ID = "0123456789abcdef0123456789abcdef"


def message_item(text: str, response_id: str = "r1") -> NewConversationItem:
    """One user message item, the shape every harness reader produces."""
    return NewConversationItem(
        type="message",
        response_id=response_id,
        data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
    )


def local_session(session_id: str, *, items: int = 1, text: str = "hi") -> LocalSessionImport:
    """A normalized local transcript as ``load_local_session`` returns it."""
    return LocalSessionImport(
        source="claude",
        external_session_id=session_id,
        workspace="/repo",
        items=tuple(message_item(f"{text} {i}", f"r{i}") for i in range(items)),
    )


class ImportTestStore(SqlAlchemyConversationStore):
    """The real SQLite conversation store, with hooks a test uses to fail or pause a write.

    Every write still lands in the database; ``conversations``, ``items`` and
    ``external`` read it back for assertions.
    """

    def __init__(self, uri: str) -> None:
        super().__init__(uri)
        # Called with (conversation_id, items) before an append lands; raise to
        # inject a storage failure.
        self.on_append: Callable[[str, list[NewConversationItem]], None] | None = None
        # Called before the external id (the dedupe key) is recorded.
        self.on_set_external: Callable[[str, str], None] | None = None
        self.deleted: list[str] = []
        self._created: list[str] = []

    def create_conversation(self, **kwargs: Any) -> Conversation:  # type: ignore[override]
        conversation = super().create_conversation(**kwargs)
        self._created.append(conversation.id)
        return conversation

    def append(  # type: ignore[override]
        self, conversation_id: str, items: list[NewConversationItem], **kwargs: Any
    ) -> list[ConversationItem]:
        if self.on_append is not None:
            self.on_append(conversation_id, items)
        return super().append(conversation_id, items, **kwargs)

    def set_external_session_id(self, conversation_id: str, value: str) -> Conversation:
        if self.on_set_external is not None:
            self.on_set_external(conversation_id, value)
        return super().set_external_session_id(conversation_id, value)

    async def delete_conversation(self, conversation_id: str, **kwargs: Any) -> bool:
        self.deleted.append(conversation_id)
        return await super().delete_conversation(conversation_id, **kwargs)

    @property
    def conversations(self) -> dict[str, Conversation]:
        """Every conversation this store created that still exists, by id."""
        found = {cid: self.get_conversation(cid) for cid in dict.fromkeys(self._created)}
        return {cid: conv for cid, conv in found.items() if conv is not None}

    @property
    def items(self) -> dict[str, list[ConversationItem]]:
        """The stored items of each conversation in :attr:`conversations`."""
        return {
            cid: list(self.list_items(cid, limit=MAX_IMPORT_ITEMS + 1).data)
            for cid in self.conversations
        }

    @property
    def external(self) -> dict[str, str]:
        """External session id -> the conversation that records it."""
        return {
            conv.external_session_id: cid
            for cid, conv in self.conversations.items()
            if conv.external_session_id
        }


class ImportStores:
    """Real SQLite conversation and permission stores in a temporary directory."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.uri = f"sqlite:///{Path(self._tmp.name) / 'imports.db'}"

    def conversation_store(self) -> ImportTestStore:
        return ImportTestStore(self.uri)

    def permission_store(self) -> SqlAlchemyPermissionStore:
        return SqlAlchemyPermissionStore(self.uri)

    def host_store(self, *, name: str = "laptop", age_s: int = 0) -> HostStore:
        """A real host store holding ``HOST_ID``, last seen ``age_s`` seconds ago."""
        store = HostStore(self.uri)
        store.upsert_on_connect(HOST_ID, name, "local")
        with get_or_create_engine(self.uri).begin() as connection:
            connection.execute(
                sa.update(SqlHost)
                .where(SqlHost.host_id == HOST_ID)
                .values(updated_at=int(time.time()) - age_s)
            )
        return store

    def close(self) -> None:
        clear_engine_cache()
        self._tmp.cleanup()


def host_record(*, name: str = "laptop", age_s: int = 0, status: str = "online") -> Host:
    """A host row whose last heartbeat was ``age_s`` seconds ago."""
    now = int(time.time())
    return Host(
        host_id=HOST_ID,
        name=name,
        user_id="local",
        status=status,
        created_at=now - 3600,
        updated_at=now - age_s,
    )


class _ServerSideWs:
    """What ``host_tunnel._receive_loop`` reads from: frames the host sent."""

    def __init__(self) -> None:
        self.inbound: asyncio.Queue[str | None] = asyncio.Queue()

    async def receive(self) -> dict[str, Any]:
        text = await self.inbound.get()
        if text is None:
            return {"type": "websocket.disconnect", "code": 1000}
        return {"type": "websocket.receive", "text": text}

    async def send_text(self, data: str) -> None:  # pragma: no cover - sender loop unused
        raise AssertionError("server frames are read off the outbound queue directly")


class _HostSideWs:
    """What the host daemon sends on: delivers straight to the server side."""

    def __init__(self, server_ws: _ServerSideWs) -> None:
        self._server_ws = server_ws
        self.sent: list[str] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)
        await self._server_ws.inbound.put(text)


class TunnelPair:
    """A registered host connection whose far end is a real ``HostProcess``.

    ``legacy_host=True`` simulates a host build that predates the protocol changes:
    it decodes only the original request fields (no frame splitting) and
    advertises no capabilities.
    """

    def __init__(
        self,
        *,
        host_name: str = "laptop",
        legacy_host: bool = False,
        registry: HostRegistry | None = None,
    ) -> None:
        # A real app's own registry, so its routes reach this host.
        self.registry = registry if registry is not None else HostRegistry()
        self.server_ws = _ServerSideWs()
        self.host_ws = _HostSideWs(self.server_ws)
        self.conn = self.registry.register(
            HOST_ID,
            ws=cast(Any, self.server_ws),
            hello=HostHelloFrame(
                version="0",
                frame_protocol_version=1,
                name=host_name,
                capabilities=[] if legacy_host else list(HOST_CAPABILITIES),
            ),
            owner=None,
            workspace_id=0,
        )
        self.host = HostProcess(
            identity=HostIdentity(host_id=HOST_ID, name=host_name),
            server_url="http://localhost:8000",
        )
        self.legacy_host = legacy_host
        # Every server -> host frame, decoded, in send order.
        self.to_host: list[Any] = []
        self._tasks: list[asyncio.Task[Any]] = []

    async def __aenter__(self) -> TunnelPair:
        self._tasks = [
            asyncio.create_task(
                host_tunnel._receive_loop(
                    cast(Any, self.server_ws),
                    self.conn,
                    HOST_ID,
                    cast(Any, None),
                    self.registry,
                    None,
                    None,
                    None,
                )
            ),
            asyncio.create_task(self._pump_to_host()),
        ]
        return self

    async def __aexit__(self, *_exc: object) -> None:
        for task in self._tasks:
            task.cancel()
        await self.host._quiesce_frame_tasks()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _pump_to_host(self) -> None:
        while True:
            frame = await self.conn.outbound_queue.get()
            if frame is None:
                return
            # Host tunnels queue only JSON text; binary body chunks are runner-tunnel only.
            text = cast(str, frame.data)
            with contextlib.suppress(ValueError):
                self.to_host.append(decode_host_frame(text))
            if self.legacy_host:
                self._dispatch_legacy(text)
            else:
                self.host._start_frame_task(cast(Any, self.host_ws), text)

    def _dispatch_legacy(self, text: str) -> None:
        msg = json.loads(text)
        kind = msg.get("kind")
        frame: HostImportLocalFrame | HostImportLocalByIdFrame
        if kind == "host.import_local":
            frame = HostImportLocalFrame(
                request_id=msg["request_id"], source=msg["source"], limit=msg["limit"]
            )
        elif kind == "host.import_local_by_id":
            frame = HostImportLocalByIdFrame(
                request_id=msg["request_id"], source=msg["source"], session_id=msg["session_id"]
            )
        else:
            return  # an old host drops every frame kind it doesn't know
        task = asyncio.create_task(self.host._handle_import_local(cast(Any, self.host_ws), frame))
        self.host._frame_tasks.add(cast(Any, task))
        task.add_done_callback(self.host._frame_tasks.discard)

    def host_frames(self) -> list[Any]:
        """Every host -> server frame the host sent, decoded."""
        return [decode_host_frame(text) for text in self.host_ws.sent]


def patch_local_sessions(
    sessions: Mapping[str, LocalSessionImport | Exception],
    *,
    load_delay_s: float = 0.0,
    before_load: Callable[[str], None] | None = None,
) -> contextlib.ExitStack:
    """Make the host's transcript readers serve ``sessions`` (oldest last).

    ``before_load`` runs on the host's reader thread before each session is read.
    """
    order = list(sessions)

    def _across(*, limit: int) -> list[tuple[str, str]]:
        return [("claude", sid) for sid in order[:limit]]

    def _recent(_source: str, *, limit: int) -> tuple[str, ...]:
        return tuple(order[:limit])

    def _load(_source: str, session_id: str) -> LocalSessionImport:
        if before_load is not None:
            before_load(session_id)
        if load_delay_s:
            time.sleep(load_delay_s)
        value = sessions[session_id]
        if isinstance(value, Exception):
            raise value
        return value

    stack = contextlib.ExitStack()
    local = "omnigent.session_import.local"
    stack.enter_context(mock.patch(f"{local}.list_recent_sessions_across_harnesses", _across))
    stack.enter_context(mock.patch(f"{local}.list_recent_local_session_ids", _recent))
    stack.enter_context(mock.patch(f"{local}.load_local_session", _load))
    return stack


@contextlib.contextmanager
def serving_features(enabled: set[Feature]) -> Iterator[set[Feature]]:
    """Serve the release features in ``enabled`` as this process's live flags.

    Yields the set itself, so a test can turn a feature off while an import runs.
    """

    def current() -> FeatureFlags:
        return FeatureFlags(enabled_features=frozenset(enabled))

    with mock.patch.object(feature_flags, "_serving_feature_flags", current):
        yield enabled


def patch_builtin_agent() -> contextlib.ExitStack:
    """Resolve the native agent without the harness registry (not under test)."""
    stack = contextlib.ExitStack()
    stack.enter_context(
        mock.patch.object(
            imports_module,
            "native_coding_agent_for_harness",
            return_value=types.SimpleNamespace(
                agent_name="claude-native-ui", display_name="Claude", presentation_labels={}
            ),
        )
    )
    return stack


def imports_app(
    conversation_store: ImportTestStore,
    *,
    host_registry: HostRegistry | None = None,
    host: Host | None = None,
    host_store: HostStore | None = None,
    ping_interval_s: float | None = None,
    permission_store: SqlAlchemyPermissionStore | None = None,
    user_id: str | None = None,
) -> FastAPI:
    """Mount the imports router with the production error-body shape.

    ``user_id`` turns auth on: every request is made as that user. A real
    ``host_store`` serves the stored host rows; without one, every host lookup
    returns ``host``.
    """
    auth_provider = (
        types.SimpleNamespace(get_user_id=lambda _request: user_id)
        if user_id is not None
        else None
    )
    router = imports_module.create_imports_router(
        cast(Any, conversation_store),
        cast(Any, types.SimpleNamespace(get=lambda _agent_id: object())),
        auth_provider=cast(Any, auth_provider),
        permission_store=cast(Any, permission_store),
        host_registry=host_registry,
        host_store=(
            host_store
            if host_store is not None
            else cast(Any, types.SimpleNamespace(get_host=lambda _host_id: host))
        ),
    )
    app = FastAPI()
    app.include_router(router, prefix="/v1")
    if ping_interval_s is not None:
        app.state.host_ping_interval_s = lambda: ping_interval_s

    @app.exception_handler(OmnigentError)
    async def _handle(_request: Request, exc: OmnigentError) -> JSONResponse:
        # Mirrors omnigent.server.app's handler: fields only add to the error object.
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {**exc.fields, "code": exc.code, "message": exc.message}},
        )

    return app


def client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def ndjson(response: httpx.Response) -> list[dict[str, Any]]:
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


class ImportPatchTestCase(unittest.TestCase):
    """Base for the import route tests: stubs the native agent, gives real stores."""

    def setUp(self) -> None:
        stack = patch_builtin_agent()
        self.addCleanup(stack.close)
        self.stores = ImportStores()
        self.addCleanup(self.stores.close)

    def new_store(self) -> ImportTestStore:
        """A real conversation store on this test's SQLite database."""
        return self.stores.conversation_store()

    def setattr(self, target: object, name: str, value: object) -> None:
        """Patch ``target.name`` for the rest of this test."""
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)


class RecordingWs:
    """A host-side socket double that records every frame the host sends."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)

    def as_ws(self) -> Any:
        """Typed as the websocket the host handlers expect."""
        return cast(Any, self)
