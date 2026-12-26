"""One AHP connection: JSON-RPC dispatch, subscriptions and live translation.

:class:`AhpConnection` is transport-agnostic. The caller feeds it each text
frame with :meth:`AhpConnection.handle_text` and gives it a coroutine that
sends a JSON object back. The server route wraps a WebSocket around it; a test
can drive it with plain function calls.

State lives only on the connection. Sequence numbers start from the current
time in microseconds so they keep increasing across reconnects, and a client
that reconnects is told to initialize again and gets fresh snapshots, which
the spec allows. Nothing is shared between connections or replicas.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Final, Protocol
from urllib.parse import unquote, urlparse

from omnigent.ahp.backend import (
    AgentEntry,
    DirectoryEntry,
    ModelOption,
    PathDeniedError,
    PathNotFoundError,
    SessionBackend,
)
from omnigent.ahp.protocol import (
    CHAT_SCHEME,
    ROOT_URI,
    SESSION_SCHEME,
    SESSION_URI_LABEL,
    AhpError,
    AhpErrorCode,
    JsonRpcErrorCode,
    SessionStatus,
    negotiate_protocol_version,
    session_uri,
    uri_path,
)
from omnigent.ahp.translate import (
    ELICITATION_TOOL_PREFIX,
    ChatTranslator,
    build_turns,
    file_uri,
    is_read,
    iso_timestamp,
    session_summary,
    status_flags,
    user_text,
    working_directories,
)

_logger = logging.getLogger(__name__)

SendFn = Callable[[dict[str, Any]], Awaitable[None]]

#: How long before a token expires the client is asked for a new one.
AUTH_REFRESH_LEAD_SECONDS: Final[float] = 120.0
#: Chats one connection may follow at once; each holds one upstream stream.
MAX_CHAT_SUBSCRIPTIONS: Final[int] = 25
#: Delay before reopening a session stream that ended or failed.
STREAM_RETRY_SECONDS: Final[float] = 2.0
#: Placeholder provider shown before the client signs in.
SIGN_IN_PROVIDER: Final[str] = "omnigent"
#: ``SessionStatus`` bits that describe activity, not read or archive state.
_ACTIVITY_BITS: Final[int] = 0b11111
#: Model id that clears a session's model override (the agent's own default).
DEFAULT_MODEL_ID: Final[str] = "default"
#: How long listing one harness's models may take before the picker shows only the default.
MODEL_OPTIONS_TIMEOUT_SECONDS: Final[float] = 5.0
#: How long ``initialize`` waits for the host's home folder before leaving it out.
DEFAULT_DIRECTORY_TIMEOUT_SECONDS: Final[float] = 3.0
#: A ``file:`` URI path that starts with a Windows drive, e.g. ``/c:/work``.
_WINDOWS_DRIVE_PATH: Final[re.Pattern[str]] = re.compile(r"^/[A-Za-z]:")


@dataclass(frozen=True)
class AuthGrant:
    """A validated client token.

    :param user_id: The Omnigent user the token maps to, e.g. ``"alice@example.com"``.
    :param expires_at: Unix time the token expires; ``None`` when unknown.
    """

    user_id: str
    expires_at: float | None = None


class Authenticator(Protocol):
    """Validates the bearer tokens a client sends with ``authenticate``."""

    def protected_resources(self) -> list[dict[str, Any]]:
        """RFC 9728 metadata advertised on every agent, e.g. an Entra API."""
        ...

    async def authenticate(self, resource: str, token: str) -> AuthGrant:
        """Validate *token* for *resource*; raise :class:`AhpError` when invalid."""
        ...


BackendFactory = Callable[[str | None], SessionBackend]


@dataclass
class _SessionView:
    """What the connection knows about one session.

    :param uri: The session's AHP URI.
    :param chat: The URI of its only chat.
    :param session_id: Omnigent session id; ``None`` while a client-created
        session is still being created.
    :param provider: AHP provider (Omnigent agent id).
    """

    uri: str
    chat: str
    session_id: str | None
    provider: str
    title: str = "Untitled session"
    #: Working directory a client-created session should start in.
    workspace: str | None = None
    row: dict[str, Any] = field(default_factory=dict)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    creation_error: str | None = None
    translator: ChatTranslator | None = None
    stream_task: asyncio.Task[None] | None = None
    #: Read state the client set on this connection; ``None`` follows the row.
    read: bool | None = None
    #: Serializes creating a client-created session on its first message.
    create_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_status: int | None = None
    #: Serializes loading the chat, which (re)starts its stream.
    chat_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def chat_uri_for(session_channel: str) -> str:
    """Return the chat URI paired with a session URI.

    :param session_channel: A session URI, e.g. ``"ahp-session:/conv_1"``.
    :returns: The chat URI with the same path, e.g. ``"ahp-chat:/conv_1"``.
    """
    path = uri_path(session_channel, SESSION_SCHEME)
    if path is None:
        raise AhpError(JsonRpcErrorCode.INVALID_PARAMS, f"Not a session URI: {session_channel}")
    return f"{CHAT_SCHEME}:/{path}"


class AhpConnection:
    """Serve AHP's root, session and chat channels for one client.

    :param send: Sends one JSON-RPC message to the client.
    :param backend_factory: Builds a :class:`SessionBackend` for a user id.
        Called once, after the user is known.
    :param authenticator: Validates ``authenticate`` tokens. ``None`` means the
        transport already identified the user (*user_id*).
    :param user_id: The user identified by the transport, or ``None``.
    :param server_version: Reported in ``serverInfo``, e.g. ``"0.40.0"``.
    :param on_auth_expired: Called when the signed-in token expires without
        a new one; the transport closes the socket. Until then every request
        is refused and no stream runs.
    """

    def __init__(
        self,
        send: SendFn,
        *,
        backend_factory: BackendFactory,
        authenticator: Authenticator | None = None,
        user_id: str | None = None,
        server_version: str | None = None,
        on_auth_expired: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._send_raw = send
        self._on_auth_expired = on_auth_expired
        self._send_lock = asyncio.Lock()
        self._backend_factory = backend_factory
        self._authenticator = authenticator
        self._user_id = user_id
        self._server_version = server_version
        self._backend: SessionBackend | None = None
        self._authenticated = authenticator is None
        self._initialized = False
        self._client_id: str | None = None
        self._seq = time.time_ns() // 1000
        self._subscriptions: set[str] = set()
        self._views: dict[str, _SessionView] = {}
        self._chat_views: dict[str, _SessionView] = {}
        self._agents: list[AgentEntry] | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._auth_refresh: asyncio.Task[None] | None = None
        self._closed = False

    # ── transport ──────────────────────────────────────────────────

    async def _send(self, message: dict[str, Any]) -> None:
        if self._closed:
            return
        async with self._send_lock:
            await self._send_raw(message)

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _spawn(self, coroutine: Awaitable[Any], name: str) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(coroutine)
        task.set_name(name)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            _logger.warning("AHP task %s failed", task.get_name(), exc_info=task.exception())

    async def handle_text(self, text: str) -> None:
        """Handle one inbound text frame.

        Requests run as tasks so a slow one (creating a session can wait for
        a host) never delays pings. Notifications run inline, in order.

        :param text: The frame, a JSON-RPC request or notification.
        """
        try:
            message = json.loads(text)
        except json.JSONDecodeError:
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": JsonRpcErrorCode.PARSE_ERROR, "message": "Invalid JSON"},
                }
            )
            return
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            return
        method = message["method"]
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if "id" in message:
            self._spawn(
                self._handle_request(message["id"], method, params), f"ahp-request-{method}"
            )
        else:
            await self._handle_notification(method, params)

    async def _handle_request(
        self, request_id: object, method: str, params: dict[str, Any]
    ) -> None:
        try:
            result = await self._dispatch_request(method, params)
            await self._send({"jsonrpc": "2.0", "id": request_id, "result": result})
        except AhpError as error:
            await self._send({"jsonrpc": "2.0", "id": request_id, "error": error.to_error()})
        except Exception:
            _logger.exception("AHP request %s failed", method)
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {
                        "code": JsonRpcErrorCode.INTERNAL_ERROR,
                        "message": f"{method} failed",
                    },
                }
            )

    @property
    def authenticated(self) -> bool:
        """Whether requests act for a user: always without an authenticator,
        otherwise once ``authenticate`` succeeded and until the token expires."""
        return self._authenticated

    async def close(self) -> None:
        """Stop every stream and release the backend."""
        self._closed = True
        tasks = list(self._tasks)
        for view in self._views.values():
            if view.stream_task is not None:
                tasks.append(view.stream_task)
        if self._auth_refresh is not None:
            tasks.append(self._auth_refresh)
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
        if self._backend is not None:
            await self._backend.aclose()

    # ── requests ───────────────────────────────────────────────────

    async def _dispatch_request(self, method: str, params: dict[str, Any]) -> Any:
        if method == "ping":
            return None
        if method == "initialize":
            return await self._initialize(params)
        if method == "reconnect":
            # Connections keep no state across sockets; the client re-initializes.
            raise AhpError(AhpErrorCode.NOT_FOUND, "Unknown client; initialize again")
        if not self._initialized:
            raise AhpError(JsonRpcErrorCode.INVALID_REQUEST, "initialize first")
        if method == "authenticate":
            return await self._authenticate(params)
        if method == "subscribe":
            return await self._subscribe(str(params.get("channel") or ""))
        if method == "listSessions":
            return await self._list_sessions()
        if method == "createSession":
            return await self._create_session(params)
        if method == "fetchTurns":
            return await self._fetch_turns(str(params.get("channel") or ""), params.get("cursor"))
        if method == "resolveSessionConfig":
            # Omnigent agents take no per-session options; echo what was sent.
            config = params.get("config")
            return {
                "schema": {"type": "object", "properties": {}},
                "values": config if isinstance(config, dict) else {},
            }
        if method == "sessionConfigCompletions":
            return {"items": []}
        if method == "resourceList":
            return await self._resource_list(params)
        if method == "resourceResolve":
            return await self._resource_resolve(params)
        if method == "disposeSession":
            raise AhpError(
                AhpErrorCode.PERMISSION_DENIED,
                "Deleting sessions is not supported from this client",
            )
        raise AhpError(
            JsonRpcErrorCode.METHOD_NOT_FOUND, f"{method} is not supported by this host"
        )

    async def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        version = negotiate_protocol_version(params.get("protocolVersions"))
        self._client_id = str(params.get("clientId") or uuid.uuid4())
        self._initialized = True
        self._subscriptions.add(ROOT_URI)
        snapshots = [await self._root_snapshot()]
        requested = params.get("initialSubscriptions")
        if self._authenticated and isinstance(requested, list):
            for channel in requested:
                if not isinstance(channel, str) or channel == ROOT_URI:
                    continue
                try:
                    snapshots.append(await self._subscribe_snapshot(channel))
                except AhpError:
                    continue
        server_info: dict[str, Any] = {"name": "omnigent"}
        if self._server_version:
            server_info["version"] = self._server_version
        result: dict[str, Any] = {
            "protocolVersion": version,
            "serverSeq": self._seq,
            "serverInfo": server_info,
            "snapshots": snapshots,
        }
        # VS Code offers a folder picker for a remote host only when it knows
        # where browsing starts (or a session already has a folder).
        default_directory = await self._default_directory()
        if default_directory is not None:
            result["defaultDirectory"] = default_directory
        return result

    async def _default_directory(self) -> str | None:
        if not self._authenticated:
            return None
        try:
            folder = await asyncio.wait_for(
                self._require_backend().default_directory(), DEFAULT_DIRECTORY_TIMEOUT_SECONDS
            )
        except Exception:
            _logger.info("AHP could not find the host's home folder", exc_info=True)
            return None
        return file_uri(folder)

    async def _resource_list(self, params: dict[str, Any]) -> dict[str, Any]:
        path = self._host_path(params.get("uri"))
        try:
            entries = await self._require_backend().list_directory(path)
        except (PathNotFoundError, PathDeniedError) as error:
            raise _path_error(error) from error
        return {"entries": [{"name": entry.name, "type": entry.type} for entry in entries]}

    async def _resource_resolve(self, params: dict[str, Any]) -> dict[str, Any]:
        uri = str(params.get("uri") or "")
        path = self._host_path(uri)
        try:
            entry: DirectoryEntry = await self._require_backend().stat_path(path)
        except (PathNotFoundError, PathDeniedError) as error:
            raise _path_error(error) from error
        result: dict[str, Any] = {"uri": uri, "type": entry.type}
        if entry.size is not None:
            result["size"] = entry.size
        if entry.modified_at is not None:
            result["mtime"] = iso_timestamp(entry.modified_at)
        return result

    @staticmethod
    def _host_path(uri: object) -> str:
        path = _file_path(uri)
        if path is None:
            raise AhpError(AhpErrorCode.NOT_FOUND, "Only file: URIs on the host can be browsed")
        return path

    def _require_backend(self) -> SessionBackend:
        if not self._authenticated:
            resources = self._authenticator.protected_resources() if self._authenticator else []
            raise AhpError(AhpErrorCode.AUTH_REQUIRED, "Sign in first", {"resources": resources})
        if self._backend is None:
            self._backend = self._backend_factory(self._user_id)
        return self._backend

    async def _authenticate(self, params: dict[str, Any]) -> dict[str, Any]:
        if self._authenticator is None:
            return {}
        grant = await self._authenticator.authenticate(
            str(params.get("resource") or ""), str(params.get("token") or "")
        )
        if self._user_id is not None and grant.user_id != self._user_id:
            raise AhpError(AhpErrorCode.PERMISSION_DENIED, "Token belongs to a different user")
        first = not self._authenticated
        self._user_id = grant.user_id
        self._authenticated = True
        self._schedule_auth_refresh(grant.expires_at)
        if first:
            self._spawn(self._publish_agents(), "ahp-agents")
        return {}

    def _schedule_auth_refresh(self, expires_at: float | None) -> None:
        if self._auth_refresh is not None:
            self._auth_refresh.cancel()
            self._auth_refresh = None
        if expires_at is None or self._authenticator is None:
            return
        resources = self._authenticator.protected_resources()
        if not resources:
            return

        async def _refresh() -> None:
            await asyncio.sleep(max(0.0, expires_at - time.time() - AUTH_REFRESH_LEAD_SECONDS))
            await self._notify(
                "auth/required",
                {"channel": ROOT_URI, "resource": resources[0], "reason": "expired"},
            )
            # A new token cancels this task; reaching expiry means none came.
            await asyncio.sleep(max(0.0, expires_at - time.time()))
            await self._expire_auth()

        self._auth_refresh = asyncio.ensure_future(_refresh())

    async def _expire_auth(self) -> None:
        """Stop acting for the user once their token has expired."""
        _logger.info("AHP sign-in expired; closing the connection")
        self._authenticated = False
        streams = [view.stream_task for view in self._views.values() if view.stream_task]
        for task in streams:
            task.cancel()
        for task in streams:
            with contextlib.suppress(BaseException):
                await task
        for view in self._views.values():
            view.stream_task = None
        backend, self._backend = self._backend, None
        if backend is not None:
            await backend.aclose()
        if self._on_auth_expired is not None:
            await self._on_auth_expired()

    async def _publish_agents(self) -> None:
        agents = await self._agent_infos()
        await self._emit(ROOT_URI, {"type": "root/agentsChanged", "agents": agents})

    async def _agent_infos(self) -> list[dict[str, Any]]:
        resources = self._authenticator.protected_resources() if self._authenticator else []
        if not self._authenticated:
            return [
                {
                    "provider": SIGN_IN_PROVIDER,
                    "displayName": "Omnigent",
                    "description": "Sign in to see your Omnigent agents",
                    "models": [],
                    "protectedResources": resources,
                }
            ]
        if self._agents is None:
            try:
                self._agents = await self._require_backend().list_agents()
            except Exception:
                _logger.warning("AHP could not list agents", exc_info=True)
                return []
        harnesses = sorted({agent.harness for agent in self._agents if agent.harness})
        catalogs = dict(
            zip(
                harnesses,
                await asyncio.gather(*(self._harness_models(h) for h in harnesses)),
                strict=True,
            )
        )
        infos: list[dict[str, Any]] = []
        for agent in self._agents:
            models = [
                {"id": DEFAULT_MODEL_ID, "provider": agent.agent_id, "name": "Agent default"}
            ]
            models.extend(
                {"id": option.model_id, "provider": agent.agent_id, "name": option.name}
                for option in catalogs.get(agent.harness or "", [])
            )
            info: dict[str, Any] = {
                "provider": agent.agent_id,
                "displayName": agent.name,
                "description": f"Omnigent agent ({agent.harness})"
                if agent.harness
                else "Omnigent agent",
                "models": models,
            }
            if resources:
                info["protectedResources"] = resources
            infos.append(info)
        return infos

    async def _harness_models(self, harness: str) -> list[ModelOption]:
        """A harness's models for the picker; empty when the host can't say in time."""
        try:
            return await asyncio.wait_for(
                self._require_backend().model_options(harness), MODEL_OPTIONS_TIMEOUT_SECONDS
            )
        except Exception:
            _logger.info("AHP could not list models for %s", harness, exc_info=True)
            return []

    async def _root_snapshot(self) -> dict[str, Any]:
        return {
            "resource": ROOT_URI,
            "state": {"agents": await self._agent_infos()},
            "fromSeq": self._seq,
        }

    async def _subscribe(self, channel: str) -> dict[str, Any]:
        if channel == ROOT_URI:
            self._subscriptions.add(ROOT_URI)
            return {"snapshot": await self._root_snapshot()}
        return {"snapshot": await self._subscribe_snapshot(channel)}

    async def _subscribe_snapshot(self, channel: str) -> dict[str, Any]:
        self._require_backend()
        if uri_path(channel, SESSION_SCHEME) is not None:
            view = await self._resolve_session(channel)
            self._subscriptions.add(channel)
            return {"resource": channel, "state": self._session_state(view), "fromSeq": self._seq}
        if uri_path(channel, CHAT_SCHEME) is not None:
            view = self._chat_views.get(channel)
            if view is None:
                path = uri_path(channel, CHAT_SCHEME)
                view = await self._resolve_session(f"{SESSION_SCHEME}:/{path}")
            if (
                channel not in self._subscriptions
                and self._chat_subscription_count() >= MAX_CHAT_SUBSCRIPTIONS
            ):
                raise AhpError(
                    AhpErrorCode.PERMISSION_DENIED, "Too many open chats on this connection"
                )
            async with view.chat_lock:
                state = await self._chat_state(view)
            self._subscriptions.add(channel)
            return {"resource": channel, "state": state, "fromSeq": self._seq}
        raise AhpError(AhpErrorCode.NOT_FOUND, f"Unknown channel {channel}")

    def _chat_subscription_count(self) -> int:
        return sum(1 for channel in self._subscriptions if channel.startswith(f"{CHAT_SCHEME}:"))

    def _register(self, view: _SessionView) -> _SessionView:
        self._views[view.uri] = view
        self._chat_views[view.chat] = view
        return view

    def _view_for_row(self, row: dict[str, Any]) -> _SessionView:
        labels = row.get("labels") if isinstance(row.get("labels"), dict) else {}
        alias = labels.get(SESSION_URI_LABEL)
        uri = (
            alias
            if isinstance(alias, str) and uri_path(alias, SESSION_SCHEME)
            else session_uri(str(row["id"]))
        )
        view = self._views.get(uri)
        if view is None:
            view = self._register(
                _SessionView(
                    uri=uri,
                    chat=chat_uri_for(uri),
                    session_id=str(row["id"]),
                    provider=str(row.get("agent_id") or ""),
                )
            )
        view.session_id = str(row["id"])
        view.provider = str(row.get("agent_id") or view.provider)
        view.title = str(row.get("title") or view.title)
        view.row = row
        view.ready.set()
        return view

    async def _resolve_session(self, uri: str) -> _SessionView:
        view = self._views.get(uri)
        if view is not None:
            return view
        backend = self._require_backend()
        path = uri_path(uri, SESSION_SCHEME)
        if path is None:
            raise AhpError(AhpErrorCode.SESSION_NOT_FOUND, f"Unknown session {uri}")
        if path.startswith("conv_"):
            try:
                row = await backend.get_session(path)
            except Exception as error:
                raise AhpError(AhpErrorCode.SESSION_NOT_FOUND, f"Unknown session {uri}") from error
            return self._view_for_row(row)
        # A URI a client chose when it created the session: find it by label.
        for row in await backend.list_sessions():
            labels = row.get("labels") if isinstance(row.get("labels"), dict) else {}
            if labels.get(SESSION_URI_LABEL) == uri:
                return self._view_for_row(await backend.get_session(str(row["id"])))
        raise AhpError(AhpErrorCode.SESSION_NOT_FOUND, f"Unknown session {uri}")

    def _view_status(self, view: _SessionView) -> int:
        if view.translator is not None:
            flags = view.translator.status()
        else:
            flags = status_flags(
                view.row.get("status"),
                pending_elicitations=len(view.row.get("pending_elicitations") or [])
                or int(view.row.get("pending_elicitations_count") or 0),
            )
        if view.row.get("archived"):
            flags |= SessionStatus.IS_ARCHIVED
        if view.read if view.read is not None else is_read(view.row):
            flags |= SessionStatus.IS_READ
        return int(flags)

    def _session_state(self, view: _SessionView) -> dict[str, Any]:
        status = self._view_status(view)
        modified = iso_timestamp(view.row.get("updated_at") or view.row.get("created_at"))
        state: dict[str, Any] = {
            "provider": view.provider,
            "title": view.title,
            "status": status,
            "lifecycle": "ready" if view.ready.is_set() else "creating",
            "activeClients": [],
            "chats": [
                {
                    "resource": view.chat,
                    "title": view.title,
                    "status": status,
                    "modifiedAt": modified,
                }
            ],
            "defaultChat": view.chat,
        }
        folders = working_directories(view.row.get("workspace") or view.workspace)
        if folders is not None:
            state["workingDirectories"] = folders
        if view.creation_error is not None:
            state["lifecycle"] = "failed"
            state["creationError"] = {
                "errorType": "creationFailed",
                "message": view.creation_error,
            }
        return state

    async def _chat_state(self, view: _SessionView) -> dict[str, Any]:
        state: dict[str, Any] = {
            "resource": view.chat,
            "title": view.title,
            "status": self._view_status(view),
            "modifiedAt": iso_timestamp(view.row.get("updated_at") or view.row.get("created_at")),
            "turns": [],
        }
        if view.session_id is None or not view.ready.is_set():
            return state
        backend = self._require_backend()
        if view.stream_task is not None:
            view.stream_task.cancel()
            view.stream_task = None
        # Open the stream before reading history so nothing falls in between;
        # events that arrive meanwhile wait in the queue.
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        opened = asyncio.Event()
        view.translator = None
        stream_task = asyncio.ensure_future(self._pump_stream(view, queue, opened))
        view.stream_task = stream_task
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(opened.wait(), timeout=10)
            row = await backend.get_session(view.session_id)
            page = await backend.items_before(view.session_id, None)
        except BaseException:
            stream_task.cancel()
            view.stream_task = None
            raise
        view.row = {**view.row, **row}
        view.title = str(row.get("title") or view.title)
        items, cursor = _trim_to_turn_start(page.items, page.older_cursor)
        turns, active_turn, seed = build_turns(
            items,
            active=row.get("status") in ("launching", "running", "waiting"),
            pending_elicitations=list(row.get("pending_elicitations") or []),
        )
        view.translator = ChatTranslator(view.uri, view.chat, seed)
        # Messages already in the snapshot may also be in the events that
        # arrived while it loaded.
        view.translator.mark_shown(
            str(item["id"]) for item in items if item.get("id") and user_text(item) is not None
        )
        # Seeds the client's model picker with the session's current model.
        state["draft"] = {
            "text": "",
            "origin": {"kind": "user"},
            "model": {"id": _current_model(view.row)},
        }
        state["turns"] = turns
        state["title"] = view.title
        state["status"] = self._view_status(view)
        if active_turn is not None:
            state["activeTurn"] = active_turn
        if cursor is not None:
            state["turnsNextCursor"] = cursor
        view.last_status = state["status"]
        queue.put_nowait({"type": "_snapshot_ready"})
        return state

    async def _pump_stream(
        self,
        view: _SessionView,
        queue: asyncio.Queue[dict[str, Any]],
        opened: asyncio.Event,
    ) -> None:
        """Follow one session's stream for as long as its chat is subscribed."""
        assert view.session_id is not None
        backend = self._require_backend()
        session_id = view.session_id
        consumer = asyncio.ensure_future(self._consume(view, queue))
        try:
            while True:
                try:
                    async for event in backend.stream(session_id, opened=opened):
                        queue.put_nowait(event)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _logger.info(
                        "AHP session stream for %s dropped; reopening", session_id, exc_info=True
                    )
                opened.set()
                await asyncio.sleep(STREAM_RETRY_SECONDS)
                # Events may have been missed: settle a turn the session finished meanwhile.
                with contextlib.suppress(Exception):
                    row = await backend.get_session(session_id)
                    if row.get("status") in ("idle", "failed"):
                        queue.put_nowait({"type": "session.status", "status": row.get("status")})
        finally:
            consumer.cancel()

    async def _consume(self, view: _SessionView, queue: asyncio.Queue[dict[str, Any]]) -> None:
        pending: list[dict[str, Any]] = []
        while True:
            event = await queue.get()
            if view.translator is None:
                if event.get("type") != "_snapshot_ready":
                    pending.append(event)
                continue
            batch = [*pending, event]
            pending.clear()
            for item in batch:
                if item.get("type") == "_snapshot_ready":
                    continue
                for channel, action in view.translator.on_event(item):
                    await self._emit(channel, action)
                if item.get("type") == "session.title":
                    view.title = str(item.get("title") or view.title)
                    # VS Code titles the open chat from its chat summary,
                    # and the session list from the session summary.
                    await self._emit(
                        view.uri,
                        {
                            "type": "session/chatUpdated",
                            "chat": view.chat,
                            "changes": {"title": view.title},
                        },
                    )
                    await self._summary_changed(view, {"title": view.title})
                await self._sync_status(view)

    async def _sync_status(self, view: _SessionView) -> None:
        status = self._view_status(view)
        previous = view.last_status
        if status == previous:
            return
        view.last_status = status
        changes: dict[str, Any] = {"status": status}
        if previous is None or (status ^ previous) & _ACTIVITY_BITS:
            # Read and archive changes don't move the session in the list.
            changes["modifiedAt"] = iso_timestamp(None)
        await self._emit(
            view.uri,
            {"type": "session/chatUpdated", "chat": view.chat, "changes": changes},
        )
        await self._summary_changed(view, changes)

    async def _summary_changed(self, view: _SessionView, changes: dict[str, Any]) -> None:
        if ROOT_URI in self._subscriptions:
            await self._notify(
                "root/sessionSummaryChanged",
                {"channel": ROOT_URI, "session": view.uri, "changes": changes},
            )

    async def _emit(
        self,
        channel: str,
        action: dict[str, Any],
        *,
        origin: dict[str, Any] | None = None,
        rejection: str | None = None,
    ) -> None:
        """Send one action envelope with the next ``serverSeq``."""
        if channel not in self._subscriptions and origin is None:
            return
        self._seq += 1
        envelope: dict[str, Any] = {
            "channel": channel,
            "action": action,
            "serverSeq": self._seq,
            "origin": origin,
        }
        if rejection is not None:
            envelope["rejectionReason"] = rejection
        await self._notify("action", envelope)

    async def _list_sessions(self) -> dict[str, Any]:
        rows = await self._require_backend().list_sessions()
        items = []
        for row in rows:
            view = self._view_for_row(row)
            summary = session_summary(row, uri=view.uri, chat=view.chat, provider=view.provider)
            if view.last_status is None:
                view.last_status = summary["status"]
            items.append(summary)
        return {"items": items}

    async def _create_session(self, params: dict[str, Any]) -> None:
        backend = self._require_backend()
        uri = str(params.get("channel") or "")
        if uri_path(uri, SESSION_SCHEME) is None:
            raise AhpError(JsonRpcErrorCode.INVALID_PARAMS, f"Not a session URI: {uri}")
        if uri in self._views:
            raise AhpError(AhpErrorCode.SESSION_ALREADY_EXISTS, f"{uri} already exists")
        if self._agents is None:
            self._agents = await backend.list_agents()
        provider = str(params.get("provider") or "")
        if provider not in {agent.agent_id for agent in self._agents}:
            raise AhpError(AhpErrorCode.PROVIDER_NOT_FOUND, f"Unknown provider {provider}")
        view = self._register(
            _SessionView(
                uri=uri,
                chat=chat_uri_for(uri),
                session_id=None,
                provider=provider,
                workspace=_working_directory(params),
            )
        )
        # VS Code creates a session as soon as its New Session view opens, so
        # the Omnigent session is created on the first message instead; a draft
        # the user abandons leaves nothing behind.
        view.ready.set()
        self._spawn(self._emit(view.uri, {"type": "session/ready"}), "ahp-session-ready")
        return

    async def _ensure_created(self, view: _SessionView) -> bool:
        """Create a client-created session's Omnigent session, once.

        :returns: Whether the session exists.
        """
        async with view.create_lock:
            if view.session_id is None and view.creation_error is None:
                await self._finish_create(view)
        return view.session_id is not None

    async def _finish_create(self, view: _SessionView) -> None:
        backend = self._require_backend()
        try:
            row = await backend.create_session(
                view.provider, labels={SESSION_URI_LABEL: view.uri}, workspace=view.workspace
            )
        except Exception as error:
            _logger.info("AHP createSession failed", exc_info=True)
            view.creation_error = str(error) or "Could not create the session"
            await self._emit(
                view.uri,
                {
                    "type": "session/creationFailed",
                    "error": {"errorType": "creationFailed", "message": view.creation_error},
                },
            )
            return
        view.session_id = str(row["id"])
        view.row = row
        view.title = str(row.get("title") or view.title)
        if ROOT_URI in self._subscriptions:
            summary = session_summary(row, uri=view.uri, chat=view.chat, provider=view.provider)
            await self._notify("root/sessionAdded", {"channel": ROOT_URI, "summary": summary})
        if view.chat in self._subscriptions:
            async with view.chat_lock:
                if view.translator is None:
                    await self._chat_state(view)

    async def _fetch_turns(self, channel: str, cursor: object) -> dict[str, Any]:
        view = self._chat_views.get(channel)
        if view is None or view.session_id is None:
            raise AhpError(AhpErrorCode.NOT_FOUND, f"Unknown chat {channel}")
        page = await self._require_backend().items_before(
            view.session_id, cursor if isinstance(cursor, str) else None
        )
        items, next_cursor = _trim_to_turn_start(page.items, page.older_cursor)
        turns, _, _ = build_turns(items, active=False)
        action: dict[str, Any] = {"type": "chat/turnsLoaded", "turns": turns}
        if next_cursor is not None:
            action["turnsNextCursor"] = next_cursor
        await self._emit(channel, action)
        return {}

    # ── client actions ─────────────────────────────────────────────

    async def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        if method == "unsubscribe":
            self._unsubscribe(str(params.get("channel") or ""))
        elif method == "dispatchAction":
            await self._dispatch_action(params)

    def _unsubscribe(self, channel: str) -> None:
        if channel == ROOT_URI:
            return
        self._subscriptions.discard(channel)
        view = self._chat_views.get(channel)
        if view is not None and view.stream_task is not None:
            view.stream_task.cancel()
            view.stream_task = None
            view.translator = None

    async def _dispatch_action(self, params: dict[str, Any]) -> None:
        channel = str(params.get("channel") or "")
        action = params.get("action")
        if not isinstance(action, dict) or not self._authenticated:
            return
        origin = {"clientId": self._client_id, "clientSeq": params.get("clientSeq")}
        view = self._chat_views.get(channel) or self._views.get(channel)
        if view is None:
            return  # Unknown channels are ignored without an echo.
        action_type = action.get("type")
        if action_type == "chat/draftChanged":
            await self._emit(channel, action, origin=origin)
            return
        if action_type in ("chat/isReadChanged", "session/isReadChanged"):
            await self._client_read(view, channel, action, origin)
            return
        if action_type == "session/isArchivedChanged" and channel == view.uri:
            await self._client_archive(view, action, origin)
            return
        if channel != view.chat:
            await self._emit(
                channel,
                action,
                origin=origin,
                rejection="This action is not supported by this host",
            )
            return
        if action_type == "chat/turnStarted":
            await self._client_turn(view, action, origin)
        elif action_type == "chat/pendingMessageSet":
            await self._client_pending_message(view, action, origin)
        elif action_type == "chat/turnCancelled":
            await self._client_cancel(view, action, origin)
        elif action_type == "chat/toolCallConfirmed":
            await self._client_confirm(view, action, origin)
        else:
            await self._emit(
                channel,
                action,
                origin=origin,
                rejection="This action is not supported by this host",
            )

    async def _client_read(
        self, view: _SessionView, channel: str, action: dict[str, Any], origin: dict[str, Any]
    ) -> None:
        read = action.get("isRead") is True
        await self._emit(channel, action, origin=origin)
        if view.read == read:
            return
        view.read = read
        await self._sync_status(view)
        if view.session_id is not None:
            self._spawn(
                self._require_backend().set_read(
                    view.session_id, read=read, updated_at=_int_or_none(view.row.get("updated_at"))
                ),
                "ahp-read-state",
            )

    async def _client_archive(
        self, view: _SessionView, action: dict[str, Any], origin: dict[str, Any]
    ) -> None:
        archived = action.get("isArchived") is True
        if view.session_id is None:
            await self._emit(
                view.uri, action, origin=origin, rejection="The session is still being created"
            )
            return
        try:
            await self._require_backend().set_archived(view.session_id, archived)
        except Exception as error:
            _logger.info("AHP archive failed", exc_info=True)
            await self._emit(
                view.uri,
                action,
                origin=origin,
                rejection=f"Could not change archive state: {error}",
            )
            return
        view.row = {**view.row, "archived": archived}
        await self._emit(view.uri, action, origin=origin)
        await self._sync_status(view)

    async def _apply_model(
        self, view: _SessionView, message: dict[str, Any], *, silent: bool = False
    ) -> None:
        """Switch the session to the model the client picked for this message, if it changed.

        :param silent: Skip the ``[System: model changed ...]`` note, for the
            first message of a session the client just created.
        """
        selection = message.get("model")
        requested = selection.get("id") if isinstance(selection, dict) else None
        if not isinstance(requested, str) or not requested or view.session_id is None:
            return
        if requested == _current_model(view.row):
            return
        override = None if requested == DEFAULT_MODEL_ID else requested
        await self._require_backend().set_model(view.session_id, override, silent=silent)
        view.row = {**view.row, "model_override": override}

    async def _client_turn(
        self, view: _SessionView, action: dict[str, Any], origin: dict[str, Any]
    ) -> None:
        if view.translator is not None and view.translator.active_turn_id is not None:
            await self._emit(
                view.chat, action, origin=origin, rejection="A turn is already running"
            )
            return
        message = action.get("message") if isinstance(action.get("message"), dict) else {}
        text = str(message.get("text") or "")
        await self._emit(view.chat, action, origin=origin)
        if view.translator is not None:
            view.translator.client_started_turn(str(action.get("turnId") or ""))
        await self._sync_status(view)
        self._spawn(
            self._send_text(view, text, str(action.get("turnId") or ""), message),
            "ahp-send-message",
        )

    async def _send_text(
        self, view: _SessionView, text: str, turn_id: str, message: dict[str, Any] | None = None
    ) -> None:
        creating = view.session_id is None
        if not await self._ensure_created(view) or view.session_id is None:
            await self._emit(
                view.chat,
                {
                    "type": "chat/error",
                    "turnId": turn_id,
                    "part": {
                        "kind": "error",
                        "error": {
                            "errorType": "creationFailed",
                            "message": view.creation_error or "Could not create the session",
                        },
                    },
                },
            )
            return
        if view.chat in self._subscriptions:
            # The chat may have been subscribed while the session was still being created.
            async with view.chat_lock:
                if view.translator is None:
                    await self._chat_state(view)
            if view.translator is not None and view.translator.active_turn_id is None:
                view.translator.client_started_turn(turn_id)
        try:
            if message is not None:
                await self._apply_model(view, message, silent=creating)
            await self._require_backend().send_message(view.session_id, text)
        except Exception as error:
            _logger.info("AHP message send failed", exc_info=True)
            if view.translator is not None and view.translator.active_turn_id == turn_id:
                for channel, failure in view.translator.on_event(
                    {
                        "type": "session.status",
                        "status": "failed",
                        "error": {"message": f"Could not send the message: {error}"},
                    }
                ):
                    await self._emit(channel, failure)
                await self._sync_status(view)

    async def _client_pending_message(
        self, view: _SessionView, action: dict[str, Any], origin: dict[str, Any]
    ) -> None:
        message = action.get("message") if isinstance(action.get("message"), dict) else {}
        text = str(message.get("text") or "")
        await self._emit(view.chat, action, origin=origin)

        async def _deliver() -> None:
            if not await self._ensure_created(view) or view.session_id is None:
                return
            await self._require_backend().send_message(view.session_id, text)
            # Omnigent queues the message itself; it shows as a new turn when consumed.
            await self._emit(
                view.chat,
                {
                    "type": "chat/pendingMessageRemoved",
                    "kind": action.get("kind") or "queued",
                    "id": action.get("id"),
                },
            )

        self._spawn(_deliver(), "ahp-queue-message")

    async def _client_cancel(
        self, view: _SessionView, action: dict[str, Any], origin: dict[str, Any]
    ) -> None:
        translator = view.translator
        if translator is None or translator.active_turn_id is None or view.session_id is None:
            await self._emit(view.chat, action, origin=origin, rejection="No turn is running")
            return
        await self._emit(view.chat, action, origin=origin)
        for channel, follow_up in translator.client_cancelled_turn():
            await self._emit(channel, follow_up)
        await self._sync_status(view)
        self._spawn(self._require_backend().interrupt(view.session_id), "ahp-interrupt")

    async def _client_confirm(
        self, view: _SessionView, action: dict[str, Any], origin: dict[str, Any]
    ) -> None:
        translator = view.translator
        tool_call_id = str(action.get("toolCallId") or "")
        elicitation_id = tool_call_id.removeprefix(ELICITATION_TOOL_PREFIX)
        if (
            translator is None
            or view.session_id is None
            or not tool_call_id.startswith(ELICITATION_TOOL_PREFIX)
            or elicitation_id not in translator.pending_elicitations()
        ):
            await self._emit(
                view.chat,
                action,
                origin=origin,
                rejection="Tool call is not waiting for confirmation",
            )
            return
        approved = action.get("approved") is True
        await self._emit(view.chat, action, origin=origin)
        for channel, follow_up in translator.answer_elicitation(elicitation_id, approved):
            await self._emit(channel, follow_up)
        await self._sync_status(view)
        self._spawn(
            self._require_backend().resolve_elicitation(
                view.session_id, elicitation_id, "accept" if approved else "decline"
            ),
            "ahp-resolve-elicitation",
        )


def _working_directory(params: dict[str, Any]) -> str | None:
    """Return the local path of the folder a client asked a new session to use.

    AHP 1.1 sends ``workingDirectories`` (the first entry is primary); 1.0
    sends ``workingDirectory``. Only ``file:`` URIs name a path on the host.

    :param params: ``createSession`` params, e.g.
        ``{"workingDirectories": ["file:///Users/dev/project"]}``.
    :returns: The path, e.g. ``"/Users/dev/project"``, or ``None``.
    """
    candidates = params.get("workingDirectories")
    uri = (
        candidates[0]
        if isinstance(candidates, list) and candidates
        else params.get("workingDirectory")
    )
    return _file_path(uri)


def _current_model(row: dict[str, Any]) -> str:
    """The model id the client's picker should show for a session.

    :param row: A session snapshot, e.g. ``{"model_override": "opus"}``.
    :returns: The override, or :data:`DEFAULT_MODEL_ID` without one.
    """
    override = row.get("model_override")
    return override if isinstance(override, str) and override else DEFAULT_MODEL_ID


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) else None


def _path_error(error: PathNotFoundError | PathDeniedError) -> AhpError:
    """Map a host path error to the AHP error for ``resource*`` requests."""
    if isinstance(error, PathDeniedError):
        return AhpError(AhpErrorCode.PERMISSION_DENIED, str(error))
    return AhpError(AhpErrorCode.NOT_FOUND, str(error))


def _file_path(uri: object) -> str | None:
    """Return the host path a ``file:`` URI names.

    :param uri: e.g. ``"file:///Users/dev/My%20Project"`` or
        ``"file:///c%3A/work"``.
    :returns: e.g. ``"/Users/dev/My Project"`` or ``"c:/work"``; ``None``
        for another scheme or an empty path.
    """
    if not isinstance(uri, str):
        return None
    parsed = urlparse(uri)
    if parsed.scheme != "file" or not parsed.path:
        return None
    path = unquote(parsed.path)
    if _WINDOWS_DRIVE_PATH.match(path):
        return path[1:]
    return path


def _trim_to_turn_start(
    items: list[dict[str, Any]], older_cursor: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    """Drop leading items that belong to a turn started on an older page.

    :param items: One page of items, oldest first.
    :param older_cursor: Cursor for the page before, or ``None`` at the start.
    :returns: ``(items, cursor)`` where the cursor, if any, loads every item
        before the first kept one.
    """
    if older_cursor is None or not items:
        return items, older_cursor
    for index, item in enumerate(items):
        if item.get("type") == "message" and item.get("role") == "user":
            return items[index:], str(items[index].get("id"))
    return items, older_cursor
