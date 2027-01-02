"""Sessions namespace — create, snapshot, post events, interrupt, stream.

Targets the server's ``/v1/sessions`` route family. This is a thin
client over the snapshot + live-tail SSE contract documented in
``server/API.md``: callers ``create()`` a session from an agent
bundle, optionally
``post_event()`` more inputs, ``stream()`` the live events, and
``get()`` a snapshot to reconcile on reconnect. There is no replay —
the server intentionally does not buffer past events.

The SDK-side ``Session`` dataclass in this module mirrors
:class:`omnigent.server.schemas.SessionResponse`. Note that the
``Session`` class exported from :mod:`omnigent_client._session` is
an unrelated higher-level ``/v1/responses`` chat helper; the two
concepts share a name because the server route is ``/v1/sessions``
and the chat helper predates the new route. To avoid surfacing the
collision in the public namespace we deliberately do NOT re-export
this module's ``Session`` from :mod:`omnigent_client.__init__` —
callers obtain it via ``client.sessions.create()``.
"""

from __future__ import annotations

import asyncio
import builtins
import json
import logging
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import quote

import httpx
from pydantic import TypeAdapter

from omnigent.harness_availability import harness_launch_availability
from omnigent.server.schemas import ServerStreamEvent
from omnigent.session_host import REQUEST_HOST_EXTENSION, set_session_host

from ._agent_catalog import AgentCatalogEntry, RegisteredAgent, RegisteredAgentCatalog
from ._child_status import child_summary_busy
from ._errors import (
    OmnigentError,
    StaleCursorError,
    raise_for_status,
    require_json_object,
    response_body,
)
from ._http import session_url
from ._timeouts import _HOST_LAUNCH_READ_TIMEOUT_S, _SSE_TIMEOUT
from ._types import PaginatedList

# Default recursion cap for the sub-agent tree helpers. Mirrors web's
# ``MAX_TREE_DEPTH`` and the REPL's ``_MAX_SUBAGENT_TREE_DEPTH`` so the SDK
# rollup, the CLI ``↓`` tree, and the web Agents rail all walk the same depth.
_DEFAULT_SUBTREE_DEPTH = 3
# Rows asked for per ``descendants=true`` page (the server's page cap), and the
# deepest tree the server returns that way; deeper walks go level by level.
_DESCENDANTS_LIMIT = 1000
_DESCENDANTS_MAX_DEPTH = 10

# Adapter that validates a single SSE ``data:`` payload against the
# typed discriminated union. Built once at module load — TypeAdapter
# caches the validator. ``ServerStreamEvent`` is a Pydantic-discriminated
# union, so the result of ``validate_python`` is one of the concrete
# event subclasses (CreatedEvent, OutputTextDeltaEvent, …) — see
# :mod:`omnigent.server.schemas`.
_SERVER_STREAM_EVENT_ADAPTER: TypeAdapter[ServerStreamEvent] = TypeAdapter(ServerStreamEvent)

# ── Module-level constants (rule 34) ─────────────────────────────────

_log = logging.getLogger("omnigent_client.sessions")

# Wire literal for the interrupt event ``type`` discriminator. Mirrors
# ``_INTERRUPT_TYPE`` in ``omnigent/server/routes/sessions.py``;
# kept as a module-level constant so :meth:`SessionsNamespace.interrupt`
# matches a single named symbol rather than an inline string.
_INTERRUPT_TYPE: str = "interrupt"


@dataclass(frozen=True)
class SessionEventInput:
    """
    Client-side mirror of :class:`omnigent.server.schemas.SessionEventInput`.

    Used as the body of ``POST /v1/sessions/{id}/events``. Frozen
    because the dataclass is
    a value object — callers should construct a new instance to model
    a new event rather than mutate an existing one.

    :param type: Discriminator for the event/input kind, e.g.
        ``"message"``, ``"function_call_output"``, ``"interrupt"``.
    :param data: Type-specific payload. Shape varies by ``type``; for
        ``"message"`` this looks like
        ``{"role": "user", "content": [{"type": "input_text",
        "text": "Hello"}]}``. For ``"interrupt"`` this is typically
        ``{}``.
    """

    type: str
    data: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> SessionEventInput:
        """
        Parse a :class:`SessionEventInput` from a JSON dict.

        :param raw: Raw JSON dict from the server. Must contain
            both ``type`` and ``data`` fields — the server schema
            (``server.schemas.SessionEventInput``) requires both.
        :returns: A typed :class:`SessionEventInput`.
        :raises KeyError: If ``type`` or ``data`` is missing from
            ``raw``. Failing loud on missing fields surfaces
            server/client schema drift instead of silently
            substituting an empty dict.
        :raises TypeError: If ``data`` is not a dict.
        """
        data = raw["data"]
        if not isinstance(data, dict):
            raise TypeError(
                f"SessionEventInput.data must be a dict, got {type(data).__name__}: {data!r}"
            )
        return cls(type=str(raw["type"]), data=data)


@dataclass(frozen=True)
class Session:
    """
    Client-side mirror of :class:`omnigent.server.schemas.SessionResponse`.

    Returned by :meth:`SessionsNamespace.create` and
    :meth:`SessionsNamespace.get`. Frozen because the dataclass models
    a single point-in-time snapshot — to observe state changes the
    caller fetches a new snapshot via :meth:`SessionsNamespace.get`.

    Note: distinct from :class:`omnigent_client._session.Session`
    (re-exported as ``omnigent_client.Session``), which is a
    higher-level chat helper over ``/v1/responses``. See this module's
    docstring for the rationale on why we do NOT re-export this class
    publicly.

    :param id: Unique session identifier (also the underlying
        conversation id), e.g. ``"conv_abc123"``.
    :param agent_id: Durable identifier of the bound agent, e.g.
        ``"ag_abc123"``. Stable across renames of the agent.
    :param agent_name: Human-readable name of the bound agent, e.g.
        ``"polly"``.
        ``None`` when the server couldn't resolve the agent row.
    :param status: Session lifecycle status. One of ``"idle"``,
        ``"running"``, or ``"failed"``.
    :param created_at: Unix epoch seconds of creation.
    :param updated_at: Unix epoch seconds of the last persisted session
        activity. Advances when conversation items are appended and on session
        metadata edits (rename, agent switch, archive), so a mid-stall rename
        resets the clock — treat it as a session-write heartbeat, not a pure
        item-append signal. ``None`` when connected to an older server that
        does not return the field.
    :param title: Optional human-readable title, e.g.
        ``"debugging auth flow"``. ``None`` when unset.
    :param labels: Session-scoped guardrails labels. Empty dict
        when no labels have been written.
    :param runner_id: Runner currently bound to this session, e.g.
        ``"runner_abc123"``. ``None`` until the client binds one.
    :param reasoning_effort: Per-session reasoning-effort hint,
        e.g. ``"high"``. ``None`` means use the agent default.
    :param items: Committed conversation items in chronological
        order as raw dicts. Empty for a freshly created session.
    :param llm_model: The LLM model identifier from the bound
        agent's spec, e.g. ``"anthropic/claude-sonnet-4-6"``.
        ``None`` when the agent has no explicit ``llm:`` block.
    :param harness: The bound agent's canonical harness, e.g.
        ``"claude-sdk"`` or ``"openai-agents"``. Lets the REPL show
        the active credential for the correct provider family
        instead of guessing it from the model. ``None`` when
        unavailable.
    :param model_override: Per-session LLM model override, e.g.
        ``"claude-opus-4-7"``. ``None`` when no override is active
        and the agent's ``llm_model`` applies. Set via the REPL's
        ``/model`` command or the web model picker; both write
        the same column so the surfaces stay in sync.
    :param context_window: Context window size in tokens looked up
        server-side from litellm, e.g. ``200_000``. ``None`` when
        the model is not in litellm's registry.
    :param last_total_tokens: Provider-reported total tokens (input +
        output) from the most recently completed task, e.g. ``45231``.
        ``None`` when no task has completed yet. Used to seed the
        context-ring on resume without waiting for the next response.
    :param last_task_error: Error details from the most recently failed
        task, e.g. ``{"code": "executor_error", "message": "..."}``
        ``None`` when no task has failed.
    :param external_session_id: Runtime-native session id this
        conversation wraps (e.g. Claude Code's session uuid for
        ``omnigent claude`` sessions). ``None`` for regular AP-only
        conversations.
    :param archived: Whether the session is archived. Archived
        sessions are hidden from the default ``list`` listing and
        returned with ``visibility="archived"`` or with
        ``visibility="all", include_archived=True``. ``False`` for normal
        sessions.
    :param host_id: Host owning this session's runner, or ``None`` when unbound.
    :param sandbox_status: Managed launch progress or failure details, when available.
    :param sub_agent_name: For sub-agent sessions, the sub-agent type
        name within the parent's spec tree, e.g. ``"summarizer"``.
        ``None`` for top-level sessions.
    :param kind: ``"default"`` for a top-level session or ``"sub_agent"``
        for a child spawned by another session. ``"default"`` when an
        older server omits the field.
    :param parent_session_id: For sub-agent sessions, the parent
        conversation's id, e.g. ``"conv_parent987"``. ``None`` for
        top-level sessions.
    :param root_conversation_id: Id of this session's spawn-tree root.
        Equals ``id`` for top-level sessions; for sub-agents it points
        at the top-level ancestor. ``None`` when the server omits it.
    :param total_cost_usd: Cumulative LLM spend in USD for this session's
        subtree, i.e. the session plus its sub-agents, e.g. ``0.42``.
        It is not this session's own spend alone. ``None`` while the
        session is unpriced (no turn has been priced yet) or when
        ``usage_included`` is ``False``.
    :param usage_by_model: Per-model breakdown of the same usage, keyed
        by the raw harness model id. Each value is the server's
        ``ModelUsage`` object as a dict (``input_tokens``,
        ``output_tokens``, ``total_tokens``, cache buckets,
        ``total_cost_usd``). ``None`` when nothing has been recorded or
        when ``usage_included`` is ``False``.
    :param usage_included: ``False`` when the snapshot was fetched with
        ``include_usage=false``, so ``total_cost_usd`` and
        ``usage_by_model`` are unknown rather than zero.
    :param pending_elicitations: Approval prompts still waiting on the user,
        as the original ``response.elicitation_request`` event dicts, e.g.
        ``[{"elicitation_id": "elicit_1", "params": {...}}]``. Empty when
        none are outstanding or the server predates the field.
    :param workspace: Absolute folder on the session's host the agent works
        in, e.g. ``"/Users/dev/project"``, or a repository URL for a managed
        host. ``None`` when the session has no workspace.
    """

    id: str
    agent_id: str
    status: str
    created_at: int
    updated_at: int | None = None
    agent_name: str | None = None
    title: str | None = None
    labels: dict[str, str] = field(default_factory=dict)
    runner_id: str | None = None
    reasoning_effort: str | None = None
    items: list[dict[str, Any]] = field(default_factory=list)
    llm_model: str | None = None
    harness: str | None = None
    model_override: str | None = None
    context_window: int | None = None
    last_total_tokens: int | None = None
    last_task_error: dict[str, str] | None = None
    external_session_id: str | None = None
    archived: bool = False
    host_id: str | None = None
    sandbox_status: dict[str, Any] | None = None
    sub_agent_name: str | None = None
    kind: str = "default"
    parent_session_id: str | None = None
    root_conversation_id: str | None = None
    total_cost_usd: float | None = None
    usage_by_model: dict[str, dict[str, Any]] | None = None
    usage_included: bool = True
    pending_elicitations: list[dict[str, Any]] = field(default_factory=list)
    workspace: str | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Session:
        """
        Parse a :class:`Session` from a JSON dict.

        :param raw: Raw JSON dict from the server. Must contain
            ``id``, ``agent_id``, ``status``, and ``created_at``.
        :returns: A typed :class:`Session`.
        :raises KeyError: If a required field is missing.
        """
        items_raw = raw.get("items", [])
        labels_raw = raw.get("labels", {})
        raw_cw = raw.get("context_window")
        raw_ltt = raw.get("last_total_tokens")
        raw_updated_at = raw.get("updated_at")
        raw_cost = raw.get("total_cost_usd")
        usage_raw = raw.get("usage_by_model")
        return cls(
            id=str(raw["id"]),
            agent_id=str(raw["agent_id"]),
            status=str(raw["status"]),
            created_at=int(raw["created_at"]),
            updated_at=int(raw_updated_at) if raw_updated_at is not None else None,
            agent_name=raw.get("agent_name"),
            title=raw.get("title"),
            labels=labels_raw if isinstance(labels_raw, dict) else {},
            runner_id=raw.get("runner_id"),
            reasoning_effort=raw.get("reasoning_effort"),
            items=items_raw if isinstance(items_raw, list) else [],
            llm_model=raw.get("llm_model"),
            harness=raw.get("harness"),
            model_override=raw.get("model_override"),
            context_window=int(raw_cw) if raw_cw is not None else None,
            last_total_tokens=int(raw_ltt) if raw_ltt is not None else None,
            last_task_error=raw.get("last_task_error"),
            external_session_id=raw.get("external_session_id"),
            archived=bool(raw.get("archived", False)),
            sub_agent_name=raw.get("sub_agent_name"),
            kind=str(raw.get("kind") or "default"),
            parent_session_id=raw.get("parent_session_id"),
            root_conversation_id=raw.get("root_conversation_id"),
            total_cost_usd=float(raw_cost) if raw_cost is not None else None,
            usage_by_model=usage_raw if isinstance(usage_raw, dict) else None,
            usage_included=bool(raw.get("usage_included", True)),
            host_id=raw.get("host_id"),
            sandbox_status=raw.get("sandbox_status"),
            pending_elicitations=[
                prompt
                for prompt in raw.get("pending_elicitations") or []
                if isinstance(prompt, dict)
            ],
            workspace=raw.get("workspace"),
        )


@dataclass(frozen=True)
class SessionListItem:
    """
    Lightweight session summary from ``GET /v1/sessions``.

    Same shape as :class:`Session` minus ``items``. Used by the
    REPL's ``/switch`` command and similar list views.

    :param id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param agent_id: Durable identifier of the bound agent.
    :param status: Derived session lifecycle status.
    :param created_at: Unix epoch seconds of creation.
    :param updated_at: Unix epoch seconds of last update.
    :param title: Optional human-readable title.
    :param labels: Session-scoped guardrails labels.
    :param runner_id: Runner currently bound to the session.
    :param host_id: Host that launched the runner for this session,
        or ``None`` for sessions without a host binding (e.g. a
        caller-managed runner). Native resume pickers rely on it to
        drop rows bound to other hosts, whose runtime state is not
        reachable from the invoking machine.
    :param reasoning_effort: Per-session reasoning-effort hint.
    :param owner: User ID of the session owner.
    :param external_session_id: Runtime-native session id this
        conversation wraps (e.g. Claude Code's session uuid for
        ``omnigent claude`` sessions). ``None`` for regular AP-only
        conversations.
    :param pending_elicitations_count: Number of approval prompts
        currently waiting on this session. Powers the web sidebar's
        "needs attention" badge so a user with several sessions
        running can tell which ones are blocked on them. ``0`` when
        the session has no outstanding prompts.
    :param archived: Whether the session is archived. Returned by
        ``list`` with ``visibility="archived"`` or with
        ``visibility="all", include_archived=True``. ``False`` for normal
        sessions.
    :param parent_session_id: Parent session for a sub-agent child; ``None``
        for top-level sessions or when omitted by an older server.
    :param workspace: Absolute folder on the session's host the agent works
        in, e.g. ``"/Users/dev/project"``, or a repository URL for a managed
        host. ``None`` when the session has no workspace.
    :param viewer_last_seen: When the caller last saw the session, Unix
        seconds, e.g. ``1717000000``; ``None`` when never recorded.
    :param viewer_unread: Whether the caller flagged the session unread.
    """

    id: str
    agent_id: str
    status: str
    created_at: int
    updated_at: int
    title: str | None = None
    labels: dict[str, str] = field(default_factory=dict)
    runner_id: str | None = None
    host_id: str | None = None
    reasoning_effort: str | None = None
    owner: str | None = None
    external_session_id: str | None = None
    pending_elicitations_count: int = 0
    archived: bool = False
    parent_session_id: str | None = None
    workspace: str | None = None
    viewer_last_seen: int | None = None
    viewer_unread: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> SessionListItem:
        """
        Parse a :class:`SessionListItem` from a JSON dict.

        :param raw: Raw JSON dict from the server.
        :returns: A typed :class:`SessionListItem`.
        :raises KeyError: If a required field is missing.
        """
        labels_raw = raw.get("labels", {})
        return cls(
            id=str(raw["id"]),
            agent_id=str(raw["agent_id"]),
            status=str(raw["status"]),
            created_at=int(raw["created_at"]),
            updated_at=int(raw["updated_at"]),
            title=raw.get("title"),
            labels=labels_raw if isinstance(labels_raw, dict) else {},
            runner_id=raw.get("runner_id"),
            host_id=raw.get("host_id"),
            reasoning_effort=raw.get("reasoning_effort"),
            owner=raw.get("owner"),
            external_session_id=raw.get("external_session_id"),
            pending_elicitations_count=raw.get("pending_elicitations_count", 0),
            archived=bool(raw.get("archived", False)),
            parent_session_id=raw.get("parent_session_id"),
            workspace=raw.get("workspace"),
            viewer_last_seen=(
                int(raw["viewer_last_seen"])
                if isinstance(raw.get("viewer_last_seen"), int)
                else None
            ),
            viewer_unread=bool(raw.get("viewer_unread", False)),
        )


@dataclass(frozen=True)
class LaunchHost:
    """
    A connected host the server can launch a session's runner on.

    :param host_id: Durable host identifier.
    :param name: Display name; the id when the host reported none.
    :param launchable: Whether it can run the requested harness (or hasn't said).
    :param unavailable_reason: Why not, e.g. ``"binary-missing"``; ``None`` when launchable.
    """

    host_id: str
    name: str
    launchable: bool = True
    unavailable_reason: str | None = None


@dataclass(frozen=True)
class HostDirectoryEntry:
    """
    One entry of a directory on a host, from ``GET /v1/hosts/{id}/filesystem``.

    :param name: Base name, e.g. ``"src"``.
    :param path: Absolute path on the host, e.g. ``"/Users/dev/project/src"``.
    :param type: ``"directory"``, ``"file"`` or ``"other"``, after symlinks.
    :param bytes: Size of a regular file; ``None`` otherwise.
    :param modified_at: Last modification, Unix epoch seconds, when known.
    """

    name: str
    path: str
    type: str
    bytes: int | None = None
    modified_at: int | None = None


@dataclass(frozen=True)
class HostDirectoryPage:
    """
    One page of a host directory listing.

    :param entries: Entries in the host's order.
    :param has_more: Whether a later page exists; pass the last entry's
        ``path`` as ``after`` to read it.
    """

    entries: list[HostDirectoryEntry]
    has_more: bool = False


class SessionsNamespace:
    """
    Client namespace for ``/v1/sessions`` endpoints.

    Provides the four operations the route module exposes: create a
    session from an uploaded agent bundle, bind it to a runner, fetch
    a snapshot, post an event into the session's input queue (or an
    interrupt that bypasses it), and live-tail the SSE stream. There
    is no replay; see the module docstring for the snapshot +
    live-tail reconnect contract.

    Session and elicitation ids are opaque single path segments: a
    method raises ``ValueError`` before sending anything when a
    caller-supplied id is empty, a dot segment, or contains ``/``.

    :param http: Pre-built ``httpx.AsyncClient`` shared with the
        parent :class:`OmnigentClient`. Owned by the parent;
        this namespace must NOT close it.
    :param base_url: Server base URL, e.g.
        ``"http://localhost:8000"``. Trailing slash already stripped
        by the parent client.
    """

    def __init__(
        self,
        http: httpx.AsyncClient,
        base_url: str,
        *,
        held_input_read_timeout_s: float | None = None,
    ) -> None:
        """
        Initialize the namespace.

        :param http: Shared ``httpx.AsyncClient`` from the parent
            client.
        :param base_url: Server base URL, e.g.
            ``"http://localhost:8000"``.
        :param held_input_read_timeout_s: Read timeout for :meth:`post_event`,
            which the server can hold until the session's runner takes the
            input, e.g. ``270.0``; ``None`` keeps the client's own timeout.
        """
        self._http = http
        self._base = base_url
        self._held_input_read_timeout_s = held_input_read_timeout_s

    async def create(
        self,
        bundle: bytes,
        *,
        filename: str = "agent.tar.gz",
        title: str | None = None,
        labels: dict[str, str] | None = None,
        reasoning_effort: str | None = None,
        workspace: str | None = None,
        host_type: str = "external",
        sandbox_provider: str | None = None,
    ) -> Session:
        """
        Create a new session from an uploaded agent bundle.

        Calls multipart ``POST /v1/sessions`` with a JSON
        ``metadata`` form part and a ``bundle`` file part. The
        endpoint returns only ``{"session_id": "..."}``, so this
        method immediately fetches ``GET /v1/sessions/{id}`` and
        returns the full typed snapshot.

        :param bundle: Gzipped agent tarball bytes.
        :param filename: Filename sent for the multipart file part,
            e.g. ``"agent.tar.gz"``.
        :param title: Optional human-readable title for the session,
            e.g. ``"debugging auth flow"``.
        :param labels: Initial guardrails labels to set. ``None``
            starts with no labels.
        :param reasoning_effort: Optional per-session reasoning
            effort, e.g. ``"high"``. ``None`` uses the agent default.
        :param workspace: Optional starting workspace. For an external
            host (the default), an absolute cwd to record on the session,
            e.g. ``"/Users/corey/projects/myapp"`` — CLI-launched sessions
            populate this with ``os.getcwd()``. For ``host_type="managed"``,
            a git repository URL (optionally ``#<branch>``) the server
            clones into the sandbox. ``None`` records no workspace.
        :param host_type: ``"external"`` (default) uploads the bundle and
            runs it on a caller-managed runner; ``"managed"`` uploads the
            bundle and has the server provision a sandbox host to run it.
        :param sandbox_provider: With ``host_type="managed"``, which
            configured sandbox provider to provision (e.g. ``"lakebox"``);
            ``None`` takes the server's first. Ignored for external hosts.
            A managed create names its new host's id (see
            :meth:`_new_managed_host_id`), so the session routes by it.
        :returns: The newly created :class:`Session` snapshot.
        :raises OmnigentError: If the server returns a non-2xx
            status.
        """
        metadata: dict[str, Any] = {}
        if title is not None:
            metadata["title"] = title
        if labels is not None:
            metadata["labels"] = labels
        if reasoning_effort is not None:
            metadata["reasoning_effort"] = reasoning_effort
        if workspace is not None:
            metadata["workspace"] = workspace
        if host_type != "external":
            metadata["host_type"] = host_type
        if sandbox_provider is not None:
            metadata["sandbox_provider"] = sandbox_provider
        requested_host_id = await self._new_managed_host_id() if host_type == "managed" else None
        extensions: dict[str, Any] = {}
        if requested_host_id is not None:
            metadata["host_id"] = requested_host_id
            extensions[REQUEST_HOST_EXTENSION] = requested_host_id
        resp = await self._http.post(
            f"{self._base}/v1/sessions",
            data={"metadata": json.dumps(metadata)},
            files={"bundle": (filename, bundle, "application/gzip")},
            extensions=extensions,
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        created = require_json_object(resp, "POST /v1/sessions")
        session_id = str(created["session_id"])
        if requested_host_id is not None:
            set_session_host(session_id, requested_host_id)
        return await self.get(session_id)

    async def _new_managed_host_id(self) -> str | None:
        """
        A fresh id for a managed create's new sandbox host, as the web client mints.

        The create and every request after it then route by the host's id from the
        start. Sent only when ``GET /v1/info`` reports
        ``request_managed_sandbox_host_id``, since older servers reject it; an
        unreadable report sends none, leaving the server to mint one.

        :returns: A 32-hex host id, or ``None``.
        """
        try:
            resp = await self._http.get(f"{self._base}/v1/info")
            info = resp.json() if resp.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return None
        if not isinstance(info, dict) or info.get("request_managed_sandbox_host_id") is not True:
            return None
        return uuid.uuid4().hex

    async def create_from_agent_id(
        self,
        agent_id: str,
        *,
        title: str | None = None,
        labels: dict[str, str] | None = None,
        reasoning_effort: str | None = None,
        workspace: str | None = None,
        host_id: str | None = None,
        host_type: Literal["external", "managed"] = "external",
        sandbox_provider: str | None = None,
    ) -> Session:
        """
        Create a new session bound to an already-registered agent.

        Calls JSON ``POST /v1/sessions`` with an ``agent_id`` body. This
        is the path for a client with no local bundle to upload — the
        agent is already registered on the server, as when connecting to
        a remote URL. Unlike :meth:`create`, the JSON route returns the
        full session snapshot, so no follow-up ``GET`` is needed.

        :param agent_id: Durable identifier of a registered agent, e.g.
            ``"ag_abc123"``.
        :param title: Optional human-readable title for the session,
            e.g. ``"debugging auth flow"``.
        :param labels: Initial guardrails labels to set. ``None``
            starts with no labels.
        :param reasoning_effort: Optional per-session reasoning
            effort, e.g. ``"high"``. ``None`` uses the agent default.
        :param workspace: Optional absolute starting cwd to record on
            the session, e.g. ``"/Users/corey/projects/myapp"``.
        :param host_id: Launch the runner on this host; read timeout is at least
            3660 seconds. Longer or unlimited client timeouts are retained.
        :param host_type: Use ``managed`` to provision a fresh sandbox host.
            Its optional workspace is a repository URL instead of a host path.
            With no *host_id*, the create names the new host's id (see
            :meth:`_new_managed_host_id`), so the session routes by it.
        :param sandbox_provider: Explicit managed sandbox provider, e.g. ``modal``.
            Only valid with ``host_type="managed"``; validated by the server.
        :returns: The newly created :class:`Session` snapshot.
        :raises OmnigentError: If the server returns a non-2xx status,
            or a host-targeted create times out before its outcome is known.
        """
        body: dict[str, Any] = {"agent_id": agent_id}
        if title is not None:
            body["title"] = title
        if labels is not None:
            body["labels"] = labels
        if reasoning_effort is not None:
            body["reasoning_effort"] = reasoning_effort
        if workspace is not None:
            body["workspace"] = workspace
        if host_id is not None:
            body["host_id"] = host_id
        if host_type != "external":
            body["host_type"] = host_type
        if sandbox_provider is not None:
            body["sandbox_provider"] = sandbox_provider
        requested_host_id = (
            await self._new_managed_host_id()
            if host_type == "managed" and host_id is None
            else None
        )
        if requested_host_id is not None:
            # The routing transport keys a JSON create by its body's host_id.
            body["host_id"] = requested_host_id
        timeout = httpx.Timeout(self._http.timeout)
        if host_id is not None and timeout.read is not None:
            timeout.read = max(timeout.read, _HOST_LAUNCH_READ_TIMEOUT_S)
        try:
            resp = await self._http.post(f"{self._base}/v1/sessions", json=body, timeout=timeout)
        except httpx.TimeoutException as exc:
            if host_id is None:
                raise
            if isinstance(exc, (httpx.ConnectTimeout, httpx.PoolTimeout)):
                raise OmnigentError(
                    f"Timed out connecting to the server to launch a runner on host {host_id!r} "
                    "(POST /v1/sessions). The launch request was not sent; "
                    "check the server connection and retry."
                ) from exc
            raise OmnigentError(
                f"Timed out waiting for runner launch on host {host_id!r} "
                "(POST /v1/sessions). The launch may still complete on the server; "
                "check the host's runners before retrying."
            ) from exc
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        created = require_json_object(resp, "POST /v1/sessions")
        session = Session.from_dict(created)
        if requested_host_id is not None:
            set_session_host(session.id, requested_host_id)
        return session

    async def resolve_agent(self, agent_name: str) -> RegisteredAgent:
        """
        Resolve a registered agent's id and harness from its display name.

        Used by clients that only know the name the user picked — the
        remote-URL chat picker lists names, but session creation binds
        by id. Searches server agents (``GET /v1/agents``), then the
        caller's own (``scope=user``, from ``omnigent agent add``); a
        session-scoped agent is not resolvable this way and raises
        ``LookupError``.

        Follows the listing cursor, so an agent past the first page
        still resolves. A walk ends quietly when the server reports
        ``has_more`` false, or when the ``scope=user`` listing answers
        401, 403, 404 or 422 (no usable user agents); a stalled listing
        raises instead of masquerading as a clean miss.

        :param agent_name: Agent display name, e.g. ``"hello_world"``.
        :returns: The matching agent's id and advertised harness.
        :raises OmnigentError: If a listing returns another non-2xx
            status, or reports ``has_more`` with a missing or non-advancing
            ``last_id`` cursor (a stalled walk, not an absent agent).
        :raises LookupError: If no registered agent has that name.
        """
        agents = await self.list_registered_agents(stop_at=agent_name)
        for agent in agents:
            if agent.name == agent_name:
                return RegisteredAgent(id=agent.id, harness=agent.harness)
        names = [agent.name for agent in agents]
        available = ", ".join(names[:50]) + (", ..." if len(names) > 50 else "")
        raise LookupError(
            f"No agent named {agent_name!r} is registered on this server. Available: {available}"
        )

    async def list_registered_agents(
        self, *, stop_at: str | None = None
    ) -> list[AgentCatalogEntry]:
        """List server and user registrations with server-first name precedence.

        :param stop_at: Stop after a validated page containing this name.
        :returns: Unique registrations in catalog order.
        :raises OmnigentError: On failed requests, malformed rows or stalled pagination.
        """
        catalog = RegisteredAgentCatalog(stop_at=stop_at)
        while not catalog.done:
            resp = await self._http.get(f"{self._base}/v1/agents", params=catalog.params)
            if catalog.skip_unavailable_scope(resp.status_code):
                break
            raise_for_status(resp.status_code, response_body(resp), resp.headers)
            catalog.add_page(require_json_object(resp, "GET /v1/agents"))
        return list(catalog.entries.values())

    async def resolve_online_runner(
        self,
        *,
        harness: str | None = None,
        canonicalize: Callable[[str], str] | None = None,
    ) -> str | None:
        """
        Find an online runner on the server that can drive *harness*.

        A remote-URL client has no local runner of its own, but the
        session still needs one bound before a turn can dispatch.
        ``GET /v1/runners`` lists the online runners owned by the
        requesting user along with the harnesses each advertises, so
        the client can bind to one the server already has.

        :param harness: Harness the session needs, e.g.
            ``"openai-agents"``. ``None`` accepts any online runner.
        :param canonicalize: Optional harness-name normalizer applied to
            both sides of the comparison, so a spec spelling that is an
            alias (``"claude"``) still matches a runner advertising the
            canonical name (``"claude-sdk"``). Mirrors the server's own
            matching. ``None`` compares the names as given.
        :returns: A matching runner id, or ``None`` when the server has
            no online runner that advertises *harness*.
        :raises OmnigentError: If the listing returns a non-2xx status.
        """
        resp = await self._http.get(f"{self._base}/v1/runners")
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        listing = require_json_object(resp, "GET /v1/runners")
        data = listing.get("data", [])
        # Accept either spelling on either side, as the server does.
        wanted = {harness} if harness is not None else set()
        if harness is not None and canonicalize is not None:
            wanted.add(canonicalize(harness))
        # Prefer a runner that advertises the harness; fall back to any
        # online runner that didn't report its harness list at all.
        unknown_harness: str | None = None
        for item in data if isinstance(data, list) else []:
            if not isinstance(item, dict) or not item.get("online"):
                continue
            runner_id = item.get("runner_id")
            if not isinstance(runner_id, str) or not runner_id:
                continue
            advertised = item.get("harnesses")
            if not isinstance(advertised, list):
                unknown_harness = unknown_harness or runner_id
                continue
            if not wanted:
                return runner_id
            names = {name for name in advertised if isinstance(name, str)}
            if canonicalize is not None:
                names |= {canonicalize(name) for name in names}
            if wanted & names:
                return runner_id
        return unknown_harness

    async def host_online(self, host_id: str) -> bool | None:
        """
        Return whether the caller's host *host_id* is connected to the server.

        :param host_id: Host id, e.g. ``"host_abc123"``.
        :returns: The host's reported status, or ``None`` when the server can't say:
            no such host or route (404), or not the caller's host (403).
        :raises ValueError: If *host_id* is not a single path segment.
        :raises OmnigentError: If the lookup fails with another non-2xx status.
        """
        if not host_id or host_id in (".", "..") or "/" in host_id:
            raise ValueError(f"invalid host id {host_id!r}")
        resp = await self._http.get(f"{self._base}/v1/hosts/{quote(host_id, safe='')}")
        if resp.status_code in (403, 404):
            return None
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        return require_json_object(resp, "GET /v1/hosts/{host_id}").get("status") == "online"

    async def list_launch_hosts(
        self,
        *,
        harness: str | None = None,
    ) -> list[LaunchHost]:
        """
        List the caller's connected hosts a runner could be launched on, with readiness.

        Skip sandbox hosts and use ``harness_launch_availability`` so readiness
        matches the server. Unknown readiness counts as launchable.

        :param harness: Harness the session needs, e.g. ``"claude-sdk"``.
        :returns: Online hosts in listing order; empty when there are none.
        :raises OmnigentError: If the listing returns a non-2xx status.
        """
        resp = await self._http.get(f"{self._base}/v1/hosts")
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        listing = require_json_object(resp, "GET /v1/hosts")
        hosts = listing.get("hosts")
        if not isinstance(hosts, list):
            raise OmnigentError("GET /v1/hosts returned an unexpected hosts listing")

        result: list[LaunchHost] = []
        for item in hosts:
            if not isinstance(item, dict) or item.get("status") != "online":
                continue
            if item.get("sandbox_provider") is not None:
                continue
            host_id = item.get("host_id")
            if not isinstance(host_id, str) or not host_id:
                continue
            name = item.get("name")
            display = name if isinstance(name, str) and name else host_id
            readiness = item.get("configured_harnesses")
            available, reason = harness_launch_availability(
                harness, readiness if isinstance(readiness, dict) else None
            )
            result.append(
                LaunchHost(
                    host_id,
                    display,
                    available is not False,
                    reason if available is False else None,
                )
            )
        return result

    async def list_host_model_options(
        self, host_id: str, harness: str
    ) -> builtins.list[dict[str, Any]]:
        """
        List the models a harness on one of the caller's hosts can run.

        A preview of the host's default catalog, as the web UI's model picker
        shows before launch: rows like ``{"id": "opus", "displayName":
        "Opus", "isDefault": True}``.

        :param host_id: Host id, e.g. ``"host_abc123"``.
        :param harness: Harness id, e.g. ``"claude-sdk"``.
        :returns: Model rows; empty when the host lists none.
        :raises ValueError: If *host_id* or *harness* is not a single path segment.
        :raises OmnigentError: On a non-2xx status: 409 when the host is
            offline or can't list models for that harness.
        """
        for segment in (host_id, harness):
            if not segment or segment in (".", "..") or "/" in segment:
                raise ValueError(f"invalid path segment {segment!r}")
        resp = await self._http.get(
            f"{self._base}/v1/hosts/{quote(host_id, safe='')}"
            f"/harnesses/{quote(harness, safe='')}/model-options"
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        models = require_json_object(
            resp, "GET /v1/hosts/{host_id}/harnesses/{harness}/model-options"
        ).get("models")
        if not isinstance(models, builtins.list):
            return []
        return [row for row in models if isinstance(row, dict)]

    async def list_host_directory(
        self,
        host_id: str,
        path: str = "~",
        *,
        limit: int = 200,
        after: str | None = None,
    ) -> HostDirectoryPage:
        """
        List a directory on one of the caller's hosts.

        Only the host's owner may browse it. The host expands ``~`` to its own
        home directory.

        :param host_id: Host id, e.g. ``"host_abc123"``.
        :param path: Absolute path on the host, e.g. ``"/Users/dev/project"``,
            or ``"~"`` for the host's home directory.
        :param limit: Maximum entries in the page, 1 to 1000.
        :param after: The ``path`` of the previous page's last entry.
        :returns: One page of entries.
        :raises ValueError: If *host_id* is not a single path segment.
        :raises OmnigentError: On a non-2xx status: 404 when the host or the
            directory does not exist, 403 when the host is someone else's,
            409 when the host is offline.
        """
        if not host_id or host_id in (".", "..") or "/" in host_id:
            raise ValueError(f"invalid host id {host_id!r}")
        url = f"{self._base}/v1/hosts/{quote(host_id, safe='')}/filesystem"
        if path != "~":
            # The route re-adds the leading slash of a POSIX path.
            url += "/" + quote(path.lstrip("/"), safe="/:~")
        params: dict[str, Any] = {"limit": limit}
        if after is not None:
            params["after"] = after
        resp = await self._http.get(url, params=params)
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        listing = require_json_object(resp, "GET /v1/hosts/{host_id}/filesystem")
        entries: list[HostDirectoryEntry] = []
        data = listing.get("data")
        for item in data if isinstance(data, builtins.list) else []:
            if not isinstance(item, dict):
                continue
            name, entry_path = item.get("name"), item.get("path")
            if not isinstance(name, str) or not isinstance(entry_path, str):
                continue
            size, modified = item.get("bytes"), item.get("modified_at")
            entries.append(
                HostDirectoryEntry(
                    name=name,
                    path=entry_path,
                    type=str(item.get("type") or "other"),
                    bytes=size if isinstance(size, int) else None,
                    modified_at=modified if isinstance(modified, int) else None,
                )
            )
        return HostDirectoryPage(entries=entries, has_more=bool(listing.get("has_more")))

    async def list(
        self,
        *,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        agent_id: str | None = None,
        agent_name: str | None = None,
        order: str = "desc",
        sort_by: str = "created_at",
        include_archived: bool = False,
        visibility: Literal["all", "mine", "shared", "archived"] = "all",
        kind: Literal["default", "sub_agent", "any"] | None = None,
    ) -> list[SessionListItem]:
        """
        List sessions with cursor-based pagination.

        Calls ``GET /v1/sessions``. Returns only sessions (conversations
        with an agent binding), not legacy conversations.

        :param limit: Maximum number of sessions to return
            (1-1000, default 20).
        :param after: Cursor — return sessions after this session ID.
        :param before: Cursor — return sessions before this session ID.
        :param agent_id: Filter to sessions bound to this agent,
            e.g. ``"ag_abc123"``. ``None`` returns all agents.
        :param agent_name: Filter to sessions whose bound agent row
            has this name, including distinct session-scoped agents
            that share the name. ``None`` returns all names.
        :param order: Sort direction, ``"desc"`` or ``"asc"``.
        :param sort_by: Column to sort on, ``"created_at"`` or
            ``"updated_at"``.
        :param include_archived: With ``visibility="all"``, include
            archived sessions alongside active ones when ``True``.
            Defaults to ``False``. Other visibility modes determine
            archive filtering themselves.
        :param visibility: ``"all"`` (default) returns all accessible
            sessions. ``"mine"`` returns owned active sessions, and
            ``"shared"`` returns accessible active sessions not owned
            by the caller. ``"archived"`` returns only archived sessions.
            Without server authentication, ``"mine"`` and ``"shared"``
            behave like ``"all"``. Always sent explicitly to the server.
        :param kind: ``"default"`` returns top-level sessions,
            ``"sub_agent"`` returns children, and ``"any"`` includes both.
            ``None`` leaves the server's top-level-only default unchanged.
        :returns: List of :class:`SessionListItem`.
        :raises StaleCursorError: If ``after``/``before`` names a session
            that has since been deleted. The walk cannot continue from
            that cursor — restart it from the first page with no cursor.
        :raises OmnigentError: On non-2xx status.
        """
        params: dict[str, str | int] = {
            "limit": limit,
            "order": order,
            "sort_by": sort_by,
            "visibility": visibility,
        }
        if after is not None:
            params["after"] = after
        if before is not None:
            params["before"] = before
        if agent_id is not None:
            params["agent_id"] = agent_id
        if agent_name is not None:
            params["agent_name"] = agent_name
        if include_archived:
            params["include_archived"] = "true"
        if kind is not None:
            params["kind"] = kind
        resp = await self._http.get(
            f"{self._base}/v1/sessions",
            params=params,
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        body = require_json_object(resp, "GET /v1/sessions")
        data = body.get("data", [])
        return [SessionListItem.from_dict(d) for d in data]  # type: ignore[attr-defined]

    async def bind_runner(
        self,
        session_id: str,
        *,
        runner_id: str,
    ) -> Session:
        """
        Bind or rebind a session to a registered runner.

        Calls ``PATCH /v1/sessions/{session_id}`` with
        ``{"runner_id": "..."}``. This is last-write-wins and
        replaces any prior binding.

        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param runner_id: Registered runner id, e.g.
            ``"runner_abc123"``.
        :returns: The updated :class:`Session` snapshot.
        :raises OmnigentError: On non-2xx status (404 when the
            session does not exist, 400 when the runner is not
            registered).
        """
        resp = await self._http.patch(
            session_url(self._base, session_id),
            json={"runner_id": runner_id},
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        return Session.from_dict(
            require_json_object(resp, "PATCH /v1/sessions/{session_id}"),
        )

    async def unbind_runner(self, session_id: str) -> Session:
        """
        Clear a session's runner binding.

        PATCHes ``{"runner_id": ""}`` (the server's clear sentinel;
        ``None`` means "leave unchanged"). Counterpart to
        :meth:`bind_runner` for the 1:1 session↔runner invariant.

        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :returns: The updated :class:`Session` snapshot.
        :raises OmnigentError: On non-2xx status (404 when the
            session does not exist).
        """
        resp = await self._http.patch(
            session_url(self._base, session_id),
            json={"runner_id": ""},
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        return Session.from_dict(
            require_json_object(resp, "PATCH /v1/sessions/{session_id}"),
        )

    async def set_reasoning_effort(
        self,
        session_id: str,
        *,
        reasoning_effort: str | None,
    ) -> Session:
        """
        Set or clear a session's reasoning-effort metadata.

        Calls ``PATCH /v1/sessions/{session_id}`` with
        ``{"reasoning_effort": "..."}``. ``None`` is sent as the
        server's explicit clear alias because omitted or JSON-null
        fields leave the current value unchanged.

        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param reasoning_effort: New effort, e.g. ``"high"``, or
            ``None`` to clear to the agent default.
        :returns: The updated :class:`Session` snapshot.
        :raises OmnigentError: On non-2xx status.
        """
        wire_effort = reasoning_effort if reasoning_effort is not None else "default"
        resp = await self._http.patch(
            session_url(self._base, session_id),
            json={"reasoning_effort": wire_effort},
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        return Session.from_dict(
            require_json_object(resp, "PATCH /v1/sessions/{session_id}"),
        )

    async def set_model_override(
        self,
        session_id: str,
        *,
        model_override: str | None,
        silent: bool = False,
    ) -> Session:
        """
        Set or clear a session's LLM model override.

        Calls ``PATCH /v1/sessions/{session_id}`` with
        ``{"model_override": "..."}``. ``None`` is sent as the
        server's explicit clear alias because omitted or JSON-null
        fields leave the current value unchanged.

        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param model_override: New model identifier, e.g.
            ``"claude-opus-4-7"``, or ``None`` to clear to the
            agent default.
        :param silent: When ``True``, persist without triggering the
            claude-native ``/model`` slash-command forward into the
            tmux pane. Use for bind-time auto-apply (e.g. the REPL's
            pre-create ``/model`` snapshot) where the visible
            slash-command item would look like an unexpected first
            message in the chat. Default ``False`` matches the
            user-driven ``/model`` flow where the live forward is the
            desired feedback.
        :returns: The updated :class:`Session` snapshot.
        :raises OmnigentError: On non-2xx status (400 on invalid
            input, 404 when the session does not exist).
        """
        wire_model = model_override if model_override is not None else "default"
        body: dict[str, object] = {"model_override": wire_model}
        if silent:
            body["silent"] = True
        resp = await self._http.patch(
            session_url(self._base, session_id),
            json=body,
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        return Session.from_dict(
            require_json_object(resp, "PATCH /v1/sessions/{session_id}"),
        )

    async def set_read_state(
        self,
        session_id: str,
        *,
        last_seen: int,
        unread: bool,
    ) -> None:
        """
        Set the caller's read state for a session.

        Calls ``PUT /v1/sessions/{session_id}/read-state``. The web UI shows a
        session as unread when it changed after ``last_seen`` or when
        ``unread`` is set.

        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param last_seen: When the caller last saw the session, Unix seconds,
            e.g. ``1717000000``.
        :param unread: Whether to flag the session unread.
        :raises OmnigentError: On non-2xx status (403 without read access).
        """
        resp = await self._http.put(
            f"{session_url(self._base, session_id)}/read-state",
            json={"last_seen": last_seen, "unread": unread},
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)

    async def set_archived(
        self,
        session_id: str,
        *,
        archived: bool,
    ) -> Session:
        """
        Archive or unarchive a session.

        Calls ``PATCH /v1/sessions/{session_id}`` with
        ``{"archived": ...}``. Archived sessions are hidden from the
        default :meth:`list` listing and surfaced with
        ``visibility="archived"`` or with
        ``visibility="all", include_archived=True``. Owner-only (the web
        UI stops the session on archive, an owner-gated lifecycle action, so archive
        is held to the same gate); note this method only flips the
        archived flag — it does not stop the session.

        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param archived: ``True`` to archive, ``False`` to unarchive.
        :returns: The updated :class:`Session` snapshot.
        :raises OmnigentError: On non-2xx status (403 without owner
            access, 404 when the session does not exist).
        """
        resp = await self._http.patch(
            session_url(self._base, session_id),
            json={"archived": archived},
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        return Session.from_dict(
            require_json_object(resp, "PATCH /v1/sessions/{session_id}"),
        )

    async def set_external_session_id(
        self,
        session_id: str,
        *,
        external_session_id: str,
    ) -> Session:
        """
        Record the runtime-native session id this session wraps.

        Calls ``PATCH /v1/sessions/{session_id}`` with
        ``{"external_session_id": "..."}``. Captured by a wrapper
        bridge from the underlying runtime (Claude Code, Codex,
        Pi, ...). Idempotent on same-value writes; the server
        returns ``400 invalid_input`` on attempted overwrite of
        a different existing value.

        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param external_session_id: Runtime-native session id,
            e.g. a Claude Code session uuid
            ``"a1b2c3d4-1234-5678-9abc-def012345678"``.
        :returns: The updated :class:`Session` snapshot.
        :raises OmnigentError: On non-2xx status (400 on
            overwrite conflict, 404 when the session does not
            exist).
        """
        resp = await self._http.patch(
            session_url(self._base, session_id),
            json={"external_session_id": external_session_id},
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        return Session.from_dict(
            require_json_object(resp, "PATCH /v1/sessions/{session_id}"),
        )

    async def set_labels(
        self,
        session_id: str,
        labels: dict[str, str],
    ) -> Session:
        """
        Upsert guardrails labels on an existing session.

        Calls ``PATCH /v1/sessions/{session_id}`` with
        ``{"labels": {...}}``. The server merges rather than replaces:
        every key in *labels* is written with its value and keys not
        mentioned keep their current value, so a partial update never
        drops other labels. Values are sent verbatim: an empty string is
        stored as ``""`` rather than removing the key (the server clears
        only its own project and pin keys on an empty value). An empty
        mapping leaves the session unchanged.

        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param labels: Label key/value pairs to write, e.g.
            ``{"team": "platform"}``.
        :returns: The updated :class:`Session` snapshot; its ``labels``
            carry the merged result.
        :raises OmnigentError: On non-2xx status (400 for a
            server-reserved key, 403 for an advisor-owned
            ``cost_control.*`` key without the bound runner's authority
            on a multi-user server, 404 when the session does not exist).
        """
        resp = await self._http.patch(
            session_url(self._base, session_id),
            json={"labels": labels},
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        return Session.from_dict(
            require_json_object(resp, "PATCH /v1/sessions/{session_id}"),
        )

    async def list_items(
        self,
        session_id: str,
        *,
        limit: int = 100,
        after: str | None = None,
        order: str = "asc",
    ) -> PaginatedList:
        """
        List items in a session with cursor-based pagination.

        Calls ``GET /v1/sessions/{session_id}/items``. Same
        pagination contract as ``GET /v1/conversations/{id}/items``.

        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param limit: Maximum number of items to return
            (1-1000, default 100).
        :param after: Cursor — return items after this item ID.
        :param order: Sort order, ``"asc"`` (chronological) or
            ``"desc"``.
        :returns: :class:`PaginatedList` with ``data``, ``has_more``,
            ``first_id``, and ``last_id``.  Pass ``result.last_id`` as
            ``after=`` to fetch the next page when ``result.has_more``.
        :raises StaleCursorError: If ``after`` names an item that has since
            been deleted. The walk cannot continue from that cursor —
            restart it from the first page with no cursor.
        :raises OmnigentError: On non-2xx status (404 when the
            session does not exist).
        """
        params: dict[str, str | int] = {"limit": limit, "order": order}
        if after is not None:
            params["after"] = after
        resp = await self._http.get(
            session_url(self._base, session_id, "items"),
            params=params,
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        body = require_json_object(resp, "GET /v1/sessions/{session_id}/items")
        return PaginatedList.from_dict(body)

    async def child_sessions(
        self,
        session_id: str,
        *,
        limit: int = 100,
        after: str | None = None,
        descendants: bool = False,
        max_depth: int | None = None,
    ) -> PaginatedList:
        """
        List sub-agent (child) sessions under a parent session.

        Calls ``GET /v1/sessions/{session_id}/child_sessions`` and
        returns a page of ``ChildSessionSummary`` dicts (``id``,
        ``title``, ``tool``, ``agent_name``, ``busy``,
        ``current_task_status``, ``last_message_preview``,
        ``pending_elicitations_count``, …). The REPL recurses this per
        node to assemble the sub-agent tree shown on the main interface.

        :param session_id: Parent session/conversation identifier,
            e.g. ``"conv_parent123"``.
        :param limit: Maximum number of children to return
            (1-1000, default 100).
        :param after: Cursor — return children after this session ID.
        :param descendants: Ask for the whole subtree in one response
            (breadth-first, each row's ``parent_session_id`` is its own
            parent and ``depth`` is set). Servers without it ignore the
            flag and return direct children, whose rows have no ``depth``.
        :param max_depth: Levels to return with *descendants*.
        :returns: :class:`PaginatedList` with ``data``, ``has_more``,
            ``first_id``, and ``last_id``.  Pass ``result.last_id`` as
            ``after=`` to fetch the next page when ``result.has_more``.
        :raises OmnigentError: On non-2xx status (404 when the
            session does not exist).
        """
        params: dict[str, str | int] = {"limit": limit}
        if after is not None:
            params["after"] = after
        if descendants:
            params["descendants"] = "true"
            if max_depth is not None:
                params["max_depth"] = max_depth
        resp = await self._http.get(
            session_url(self._base, session_id, "child_sessions"),
            params=params,
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        body = require_json_object(resp, "GET /v1/sessions/{session_id}/child_sessions")
        return PaginatedList.from_dict(body)

    async def child_sessions_tree(
        self,
        session_id: str,
        *,
        max_depth: int = _DEFAULT_SUBTREE_DEPTH,
        limit: int = 100,
        expand: Callable[[Mapping[str, Any]], bool] | None = None,
    ) -> builtins.list[dict[str, Any]]:
        """List the whole sub-agent subtree under *session_id*, flattened.

        Asks the server for the whole subtree (``descendants=true``, paged).
        A server without that, or a spawn tree too big for it, answers with
        one level instead; that page is reused as the first level of a
        breadth-first walk of :meth:`child_sessions`, mirroring web's
        ``useChildSessions`` per-node fetch. Either way the result is what
        that walk returns, including *limit* children per parent.
        Each returned row is the raw ``ChildSessionSummary`` dict with an added
        ``parent_id`` recording the session it was queried under, so callers can
        reconstruct the hierarchy. *session_id* itself is not included.

        This is the shared recursion behind both the CLI ``↓`` sub-agent tree
        (the REPL seeds its registry from this) and :meth:`subtree_busy`.

        :param session_id: Root parent session identifier.
        :param max_depth: Levels to descend (1 = direct children only). Capped
            to match the CLI tree and the web Agents rail.
        :param limit: Per-level page size passed to :meth:`child_sessions`.
        :param expand: Optional predicate over a returned row deciding whether
            to fetch that row's own children. ``None`` descends into every row.
            A poller passes one to skip subtrees it already knows have settled,
            so their unchanged rows aren't re-fetched; *session_id* itself is
            always expanded.
        :returns: Flattened list of child-session summary dicts, each carrying a
            ``parent_id`` key (empty when the session has no sub-agents).
        :raises OmnigentError: On non-2xx status (404 when the session does not
            exist).
        """
        if max_depth <= 0:
            return []
        first: PaginatedList | None = None
        if max_depth <= _DESCENDANTS_MAX_DEPTH:
            rows, first = await _descendant_rows(self, session_id, max_depth)
            if rows is not None:
                return _limit_children_per_parent(rows, session_id, limit)
        nodes: list[dict[str, Any]] = []
        seen: set[str] = {session_id}
        frontier: list[str] = [session_id]
        depth = 0
        while frontier and depth < max_depth:
            next_frontier: list[str] = []
            for parent_id in frontier:
                if depth == 0 and first is not None:
                    # An older server answered the descendants request with
                    # this level; reuse it rather than asking again.
                    page = PaginatedList(data=first.data[:limit], has_more=first.has_more)
                else:
                    page = await self.child_sessions(parent_id, limit=limit)
                for row in page.data:
                    if not isinstance(row, dict):
                        continue
                    sid = row.get("id")
                    if not isinstance(sid, str) or sid in seen:  # cycle / dupe guard
                        continue
                    seen.add(sid)
                    node = {**row, "parent_id": parent_id}
                    nodes.append(node)
                    if expand is None or expand(node):
                        next_frontier.append(sid)
            frontier = next_frontier
            depth += 1
        return nodes

    async def subtree_busy(
        self,
        session_id: str,
        *,
        max_depth: int = _DEFAULT_SUBTREE_DEPTH,
        limit: int = 100,
    ) -> bool:
        """Whether any sub-agent anywhere under *session_id* is still working.

        The queryable rollup an SDK driver needs: a parent's own ``status`` is
        per-session and reads ``idle`` once it delegates and returns to its own
        prompt, even while its sub-agents run. This recurses the subtree
        (:meth:`child_sessions_tree`) and applies the canonical
        :func:`omnigent_client.child_summary_busy` predicate — the same "busy"
        definition the CLI badge and the web ``SubagentsPanel`` use — so an
        eval loop can gate "your turn" on real subtree activity.

        Point-in-time (no subscription); re-call for a fresh value.

        :param session_id: Root parent session identifier.
        :param max_depth: Levels to descend (see :meth:`child_sessions_tree`).
        :param limit: Per-level page size.
        :returns: ``True`` while any descendant is busy, else ``False``.
        :raises OmnigentError: On non-2xx status.
        """
        nodes = await self.child_sessions_tree(session_id, max_depth=max_depth, limit=limit)
        return any(child_summary_busy(node) for node in nodes)

    async def get(
        self,
        session_id: str,
        *,
        include_items: bool = True,
        include_liveness: bool = True,
        include_live_status: bool = True,
        include_usage: bool = True,
    ) -> Session:
        """
        Fetch the current snapshot of a session.

        Calls ``GET /v1/sessions/{session_id}``. The returned
        :class:`Session` includes committed items and any pending
        queued inputs — clients use this on reconnect to reconcile
        state observed via :meth:`stream`.

        The ``include_*`` flags let a poller that reads only a few fields
        (status, labels) skip the snapshot's expensive parts. Only flags set to
        ``False`` are sent, so the default request is unchanged and older
        servers, which ignore unknown parameters, still answer.

        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param include_items: ``False`` skips the committed-items read
            (``items`` is then empty).
        :param include_liveness: ``False`` skips the runner/host liveness
            lookup (``runner_online`` / ``host_online`` are then unset).
        :param include_live_status: ``False`` reports the cached status
            instead of probing the bound runner.
        :param include_usage: ``False`` skips the subtree usage read.
        :returns: The current :class:`Session` snapshot.
        :raises OmnigentError: If the server returns a non-2xx
            status (404 when the session does not exist).
        """
        flags = {
            "include_items": include_items,
            "include_liveness": include_liveness,
            "include_live_status": include_live_status,
            "include_usage": include_usage,
        }
        params = {name: "false" for name, enabled in flags.items() if not enabled}
        resp = await self._http.get(
            session_url(self._base, session_id),
            params=params or None,
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        return Session.from_dict(require_json_object(resp, "GET /v1/sessions/{session_id}"))

    async def delete(
        self,
        session_id: str,
        *,
        delete_branch: bool = False,
    ) -> None:
        """
        Delete a session and the resources the server holds for it.

        Calls ``DELETE /v1/sessions/{session_id}``. The server stops any
        running turn, tears down runner-side resources, removes the
        session's files and drops the conversation row, so a later
        :meth:`get` raises a 404 :class:`OmnigentError`. Owner-only.

        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param delete_branch: When ``True`` and the session has a
            server-created git worktree, also remove that worktree and
            delete its branch on the host (sent as
            ``?delete_branch=true``). Ignored for sessions without a
            worktree.
        :raises OmnigentError: On non-2xx status (403 when the caller is
            not the owner, 404 when the session does not exist, 409 when
            ``delete_branch=True`` and the host is offline so worktree
            cleanup cannot run).
        """
        resp = await self._http.delete(
            session_url(self._base, session_id),
            params={"delete_branch": "true"} if delete_branch else None,
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)

    async def post_event(
        self,
        session_id: str,
        event: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Post an event/input item to a running session.

        Calls ``POST /v1/sessions/{session_id}/events``. The body
        is a single event dict matching :class:`SessionEventInput`
        on the wire. The server returns 202 with a small ack body
        (``{"queued": true, "item_id": "..."}`` for persisted
        item events; ``{"queued": false}`` for interrupt / approval).

        :param session_id: Session/conversation identifier, e.g.
            ``"conv_abc123"``.
        :param event: The event payload, e.g.
            ``{"type": "message", "data": {"role": "user",
            "content": [{"type": "input_text",
            "text": "Hello"}]}}``. Must contain a ``type`` key;
            ``data`` shape is validated server-side per ``type``.
        :raises OmnigentError: If the server returns a non-2xx
            status (404 when the session does not exist).
        """
        # The server can hold an input until the session's runner reconnects or is relaunched.
        timeout = httpx.Timeout(self._http.timeout)
        if self._held_input_read_timeout_s is not None and timeout.read is not None:
            timeout.read = max(timeout.read, self._held_input_read_timeout_s)
        resp = await self._http.post(
            session_url(self._base, session_id, "events"),
            json=event,
            timeout=timeout,
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        return require_json_object(resp, "POST /v1/sessions/{session_id}/events")

    async def resolve_elicitation(
        self,
        session_id: str,
        elicitation_id: str,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Resolve an outstanding elicitation via its dedicated URL.

        Calls ``POST /v1/sessions/{session_id}/elicitations/
        {elicitation_id}/resolve`` with the MCP-shape
        ``ElicitationResult`` body — the URL-based counterpart to
        delivering the verdict as a ``{"type": "approval", ...}``
        event through :meth:`post_event`. The elicitation id travels
        in the URL path; the body carries only ``action`` (and
        optional form ``content``). Both paths converge on the same
        server-side resolver, so the effect is identical; routing
        through the URL keeps human approval on a dedicated,
        owner-gated path rather than an in-band session event.

        :param session_id: Session/conversation identifier, e.g.
            ``"conv_abc123"``.
        :param elicitation_id: Correlation id of the elicitation to
            resolve, e.g. ``"elicit_abc123"``.
        :param result: MCP ``ElicitationResult`` body, e.g.
            ``{"action": "accept"}`` or ``{"action": "accept",
            "content": {"choice": "a"}}``. ``action`` is one of
            ``"accept"`` / ``"decline"`` / ``"cancel"``.
        :returns: The server ack dict (``{"queued": false}``).
        :raises OmnigentError: If the server returns a non-2xx
            status (404 when the session does not exist).
        """
        resp = await self._http.post(
            session_url(self._base, session_id, "elicitations", elicitation_id, "resolve"),
            json=result,
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        return require_json_object(
            resp,
            f"POST /v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        )

    async def fork(
        self,
        source_session_id: str,
        *,
        title: str | None = None,
        up_to_response_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Fork an existing session into a new session.

        Calls ``POST /v1/sessions/{source_session_id}/fork``.
        Deep-copies the source session's items into a new session
        with the same agent binding.

        :param source_session_id: ID of the session to fork, e.g.
            ``"conv_abc123"``.
        :param title: Optional title for the forked session. When
            ``None``, the server derives one from the source.
        :param up_to_response_id: Optional truncation point, e.g.
            ``"resp_abc123"``. When set, the fork copies history only
            up to and including that response; ``None`` copies the
            full history.
        :returns: Raw response dict matching the ``SessionResponse``
            shape: ``id``, ``agent_id``, ``status``, ``created_at``,
            ``title``, ``labels``, ``reasoning_effort``, and
            ``items``.
        :raises OmnigentError: 404 if *source_session_id* does
            not exist; 400 if the source has no agent binding or
            *up_to_response_id* names no response in the source.
        """
        body: dict[str, Any] = {}
        if title is not None:
            body["title"] = title
        if up_to_response_id is not None:
            body["up_to_response_id"] = up_to_response_id
        resp = await self._http.post(
            session_url(self._base, source_session_id, "fork"),
            json=body,
        )
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
        return require_json_object(
            resp,
            f"POST /v1/sessions/{source_session_id}/fork",
        )

    async def compact(self, session_id: str) -> None:
        """
        Request explicit context compaction for a session.

        Convenience wrapper over :meth:`post_event` that posts a
        ``{"type": "compact", "data": {}}`` control event. The server
        runs compaction without appending a user message or starting a
        normal agent turn.

        :param session_id: Session/conversation identifier, e.g.
            ``"conv_abc123"``.
        :raises OmnigentError: If the server returns a non-2xx status.
        """
        await self.post_event(
            session_id,
            {"type": "compact", "data": {}},
        )

    async def interrupt(self, session_id: str) -> None:
        """
        Interrupt a running session.

        Convenience wrapper over :meth:`post_event` that posts an
        ``{"type": "interrupt", "data": {}}`` event. The server
        bypasses the input queue and cancels the loop directly,
        co-emitting ``response.incomplete`` (``reason=
        "user_interrupt"``) and ``session.interrupted`` on the
        stream.

        :param session_id: Session/conversation identifier, e.g.
            ``"conv_abc123"``.
        :raises OmnigentError: If the server returns a non-2xx
            status (404 when the session does not exist).
        """
        await self.post_event(
            session_id,
            {"type": _INTERRUPT_TYPE, "data": {}},
        )

    async def stream(
        self,
        session_id: str,
        *,
        opened: asyncio.Event | None = None,
    ) -> AsyncIterator[ServerStreamEvent]:
        """
        Live-tail the session's SSE event stream.

        Calls ``GET /v1/sessions/{session_id}/stream``. Yields one
        :class:`ServerStreamEvent` per server event in arrival order. The
        server does NOT replay history; on reconnect, callers should
        open a new stream and reconcile via :meth:`get`.

        Iteration ends cleanly when the server closes the stream
        (the ``[DONE]`` sentinel). Network errors propagate to the
        caller — auto-reconnect lives at the application layer
        because the snapshot/dedupe step is application-specific.

        :param session_id: Session/conversation identifier, e.g.
            ``"conv_abc123"``.
        :param opened: Set once the server accepts the stream, before its first event.
        :yields: :class:`ServerStreamEvent` envelopes whose ``type`` is a
            :class:`omnigent.server.schemas.ServerStreamEvent`
            member and whose ``data`` is the event-specific payload
            dict.
        :raises OmnigentError: If the server returns a non-2xx
            status when opening the stream (404 when the session
            does not exist).
        """
        async for event in _stream_session_events(
            self._http,
            self._base,
            session_id,
            opened=opened,
        ):
            yield event


# ── Helpers ─────────────────────────────────────────────────────────


async def _stream_session_events(
    http: httpx.AsyncClient,
    base_url: str,
    session_id: str,
    *,
    opened: asyncio.Event | None = None,
) -> AsyncIterator[ServerStreamEvent]:
    """
    Open a single SSE connection and yield parsed
    :class:`ServerStreamEvent` instances.

    Does NOT handle reconnection — that is the caller's
    responsibility. Network errors (``httpx.RemoteProtocolError``,
    ``httpx.ReadTimeout``, etc.) propagate.

    :param http: Shared ``httpx.AsyncClient``.
    :param base_url: Server base URL, e.g.
        ``"http://localhost:8000"``.
    :param session_id: Session/conversation identifier whose stream
        to subscribe to, e.g. ``"conv_abc123"``.
    :param opened: Set once the server accepts the stream.
    :yields: :class:`ServerStreamEvent` envelopes parsed from the SSE
        ``data:`` payload.
    :raises OmnigentError: If the stream open fails with a non-2xx
        status, including a redirect that was not followed.
    :raises httpx.TooManyRedirects: If on-origin redirects loop past
        httpx's limit.
    """
    async with http.stream(
        "GET",
        session_url(base_url, session_id, "stream"),
        timeout=_SSE_TIMEOUT,
    ) as resp:
        if resp.status_code >= 400:
            await resp.aread()
            raise_for_status(resp.status_code, response_body(resp), resp.headers)
        elif 300 <= resp.status_code < 400:
            # OmnigentClient follows redirects, so a 3xx here was not
            # followable (no Location header, a 304, or a caller-supplied
            # client with redirects disabled). Parsing its non-SSE body
            # would yield a silent, error-free, empty stream — fail loud
            # instead.
            raise OmnigentError(
                f"stream open returned a 3xx response (status {resp.status_code}) "
                "instead of an event stream",
                resp.status_code,
            )
        if opened is not None:
            opened.set()

        async for event in _parse_sse_lines(resp.aiter_lines()):
            yield event


async def _parse_sse_lines(
    line_stream: AsyncIterator[str],
) -> AsyncIterator[ServerStreamEvent]:
    """
    Parse raw SSE text lines into :class:`ServerStreamEvent` instances.

    Expects the standard SSE framing emitted by the server's
    ``_format_sse`` helper: ``event: <type>`` followed by
    ``data: <json>``, separated by blank lines. The ``[DONE]``
    sentinel terminates the stream cleanly. Each ``data:`` JSON
    payload is the full envelope dict ``{"type": ..., "data": ...}``
    that the server publishes; we feed it into Pydantic to enforce
    the :class:`ServerStreamEvent` discriminator.

    Malformed payloads (non-JSON, non-dict, unknown event type) are
    logged and skipped so a single bad event does not poison the
    stream — same forward-compatibility posture as ``_sse.py``.

    :param line_stream: Async iterator of text lines from
        ``httpx.Response.aiter_lines()``.
    :yields: Parsed :class:`ServerStreamEvent` instances.
    """
    current_event: str | None = None

    async for line in line_stream:
        line = line.rstrip("\r\n")

        if line.startswith("event: "):
            current_event = line[7:]
        elif line.startswith("data: ") and current_event is not None:
            data_str = line[6:]
            if data_str.strip() == "[DONE]":
                return
            parsed = _try_parse_envelope(data_str)
            if parsed is not None:
                yield parsed
            current_event = None
        elif line == "":
            current_event = None


def _try_parse_envelope(raw: str) -> ServerStreamEvent | None:
    """
    Parse a single SSE ``data:`` payload into a typed
    :data:`ServerStreamEvent`.

    The server emits each event with a flat shape carrying the
    fields documented on the matching subclass in
    :mod:`omnigent.server.schemas` (e.g. ``{"type":
    "response.output_text.delta", "delta": "Hello",
    "sequence_number": 5}``). The
    :data:`_SERVER_STREAM_EVENT_ADAPTER` dispatches on ``type`` to
    the right concrete model; unknown event names raise
    ``ValueError`` from the validator and are logged + skipped here
    for forward compatibility.

    :param raw: Raw JSON string from an SSE ``data:`` field, e.g.
        ``'{"type": "response.output_text.delta", "delta": "Hi"}'``.
    :returns: A typed :data:`ServerStreamEvent` (one of the
        concrete event subclasses), or ``None`` if the payload is
        malformed or names an unknown event type.
    """
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        _log.warning("Failed to parse SSE data: %s", raw[:200])
        return None
    if not isinstance(decoded, dict):
        _log.warning("SSE data is not a JSON object: %s", raw[:200])
        return None
    try:
        return _SERVER_STREAM_EVENT_ADAPTER.validate_python(decoded)
    except ValueError as exc:
        # ValueError covers Pydantic ValidationError (a subclass) for
        # unknown discriminator values and missing required fields.
        # Log + skip so a single bad event does not abort the
        # iteration; the caller still observes every well-formed
        # event in arrival order.
        _log.debug("Skipping unparseable session event: %s (%s)", raw[:200], exc)
        return None


def _limit_children_per_parent(
    rows: list[dict[str, Any]], root_id: str, limit: int
) -> list[dict[str, Any]]:
    """Keep what a level-by-level walk with page size *limit* would have seen.

    The walk reads the first *limit* children of each node (newest first),
    so it never reaches children it did not read or anything below them.

    :param rows: Breadth-first ``descendants=true`` rows.
    :param root_id: Session the subtree hangs off.
    :param limit: Children kept per parent.
    :returns: Kept rows, each with ``parent_id`` set to its parent.
    """
    reached = {root_id}
    kept_per_parent: dict[str, int] = {}
    kept: list[dict[str, Any]] = []
    for row in rows:
        parent_id, child_id = row.get("parent_session_id"), row.get("id")
        if not isinstance(parent_id, str) or not isinstance(child_id, str):
            continue
        if parent_id not in reached:
            continue
        if kept_per_parent.get(parent_id, 0) >= limit:
            continue
        kept_per_parent[parent_id] = kept_per_parent.get(parent_id, 0) + 1
        reached.add(child_id)
        kept.append({**row, "parent_id": parent_id})
    return kept


async def _descendant_rows(
    sessions: SessionsNamespace, session_id: str, max_depth: int
) -> tuple[list[dict[str, Any]] | None, PaginatedList | None]:
    """Read the subtree with ``descendants=true``, following its pages.

    :param sessions: Namespace whose :meth:`~SessionsNamespace.child_sessions` is read.
    :param session_id: Root parent session identifier.
    :param max_depth: Levels to return.
    :returns: ``(rows, None)`` when the server returned the subtree;
        ``(None, page)`` when it answered with one level instead (a server
        without the flag, or a tree too big for it), so the caller walks
        levels starting from *page*; or ``(None, None)`` when a later page
        could not continue, so the caller walks from scratch.
    """
    page = await sessions.child_sessions(
        session_id, limit=_DESCENDANTS_LIMIT, descendants=True, max_depth=max_depth
    )
    rows = [row for row in page.data if isinstance(row, dict)]
    if any(row.get("depth") is None for row in rows):
        return None, page
    while page.has_more and page.last_id:
        try:
            page = await sessions.child_sessions(
                session_id,
                limit=_DESCENDANTS_LIMIT,
                after=page.last_id,
                descendants=True,
                max_depth=max_depth,
            )
        except StaleCursorError:
            # The tree changed past what one read covers; restart the walk.
            return None, None
        more = [row for row in page.data if isinstance(row, dict)]
        # A continuation is never empty or depth-less; either means this page
        # is not part of the same subtree, so the pages cannot be stitched.
        if not more or any(row.get("depth") is None for row in more):
            return None, None
        rows.extend(more)
    return rows, None
