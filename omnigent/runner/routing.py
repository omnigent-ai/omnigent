"""Conversation-aware runner routing for the Omnigent server.

The tunnel registry is the source of truth for online runners. This
module turns that registry into the one dispatch decision the server
needs: given a conversation and harness kind, read the bound runner and
return an ``httpx`` client that talks to that runner over the WebSocket
tunnel.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import httpx

from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.harness_aliases import canonicalize_harness
from omnigent.runner.transports.ws_tunnel.transport import WSTunnelTransport
from omnigent.runtime import telemetry
from omnigent.runtime.harnesses import _HARNESS_MODULES
from omnigent.scheduled_context import add_scheduled_run_header
from omnigent.spec import AgentSpec
from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.entities import Agent, Conversation
    from omnigent.runner.transports.ws_tunnel.registry import RunnerSession, TunnelRegistry
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.host_registry import HostRegistry
    from omnigent.stores import AgentStore, ConversationStore
    from omnigent.stores.host_store import HostStore


_EXECUTOR_TYPE_TO_HARNESS: dict[str, str] = {"claude_sdk": "claude-sdk"}
#: The only labels :func:`routing_host_session` reads while following a chain.
ROUTING_LABEL_KEYS = (SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY)


def runner_dispatch_harness(spec: AgentSpec) -> str | None:
    """
    Return the runner-routed harness for an agent spec, if any.

    Mirrors the harness selection in
    :func:`omnigent.runtime.workflow._create_executor`: direct
    executors return ``None`` unless they explicitly name a harness.

    :param spec: Parsed agent spec from the agent cache.
    :returns: Harness key, e.g. ``"codex"``, when the executor is
        runner-routed; otherwise ``None``.
    """
    executor_type = spec.executor.type
    harness = spec.executor.config.get("harness")
    if not harness:
        harness = _EXECUTOR_TYPE_TO_HARNESS.get(executor_type, executor_type)
    canonical = canonicalize_harness(harness) or harness
    return canonical if canonical in _HARNESS_MODULES else None


@dataclass(frozen=True)
class RoutedRunner:
    """
    Runner selected for a conversation dispatch.

    :param runner_id: Runner UUID, e.g.
        ``"runner_0123456789abcdef"``.
    :param client: ``httpx.AsyncClient`` that routes requests to
        ``runner_id`` through the tunnel registry.
    """

    runner_id: str
    client: httpx.AsyncClient


def routing_host_id(
    conv: Conversation,
    conversation_store: ConversationStore,
    *,
    max_ancestor_reads: int = 16,
    label_keys: tuple[str, ...] | None = None,
    ancestry: dict[str, Conversation | None] | None = None,
) -> str | None:
    """
    Return the host whose replica serves *conv*'s runner tunnel.

    A host-bound session is served by its own ``host_id``. Sub-agents and
    side chats can share another session's runner without owning its host
    binding. Follow their parent or fork source to identify the shared tunnel's
    replica, so a routing miss is distinguished from a dead runner.

    :param conv: Conversation whose runner is being routed.
    :param conversation_store: Store used to read the ancestor rows.
    :param max_ancestor_reads: Read budget, including the root fallback.
    :param ancestry: Request-scoped rows already read, filled by each read here, so
        several routings in one request share their ancestor reads.
    :returns: The routing host id, or ``None`` when no host is bound anywhere
        in the chain or the read budget is exhausted.
    """
    owner = routing_host_session(
        conv,
        conversation_store,
        max_ancestor_reads=max_ancestor_reads,
        label_keys=label_keys,
        ancestry=ancestry,
    )
    return owner.host_id if owner is not None else None


def runner_host_id(
    conv: Conversation,
    conversation_store: ConversationStore,
    *,
    max_ancestor_reads: int = 16,
    label_keys: tuple[str, ...] | None = None,
    ancestry: dict[str, Conversation | None] | None = None,
) -> str | None:
    """
    Return the host *conv* runs on, or ``None`` when that can't be established.

    A sub-agent or side chat that shares an ancestor's runner runs where the first session on
    that runner runs, whatever ``host_id`` its own row names. A session with no runner yet is
    placed as :func:`routing_host_id` routes it.

    :param max_ancestor_reads: Read budget; a longer chain returns ``None``.
    :param label_keys: Labels to load for each ancestor read; ``None`` loads all.
    :param ancestry: Request-scoped rows already read, filled by each read here.
    :returns: The host of the session that holds *conv*'s runner, or ``None`` when that
        session has no host, an ancestor is missing, or the chain is cyclic or too long.
    """
    if conv.runner_id is None:
        return routing_host_id(
            conv,
            conversation_store,
            max_ancestor_reads=max_ancestor_reads,
            label_keys=label_keys,
            ancestry=ancestry,
        )
    holder = conv
    visited = {conv.id}
    for _ in range(max_ancestor_reads):
        if holder.kind == "sub_agent":
            ancestor_id = holder.parent_conversation_id
        elif holder.kind == "default" and holder.labels.get(SIDE_CHAT_LABEL_KEY) == "1":
            ancestor_id = holder.labels.get(SIDE_CHAT_SOURCE_LABEL_KEY)
        else:
            return holder.host_id
        if ancestor_id is None:
            return holder.host_id
        if ancestor_id in visited:
            return None
        visited.add(ancestor_id)
        ancestor = read_conversation_once(
            conversation_store, ancestor_id, label_keys, ancestry=ancestry
        )
        if ancestor is None:
            return None
        if ancestor.runner_id != conv.runner_id:
            return holder.host_id
        holder = ancestor
    return None


def read_conversation_once(
    conversation_store: ConversationStore,
    conversation_id: str,
    label_keys: tuple[str, ...] | None,
    *,
    ancestry: dict[str, Conversation | None] | None = None,
) -> Conversation | None:
    """Read a conversation, reusing *ancestry* when it already holds the row.

    :param label_keys: Labels to load; ``None`` loads all.
    :param ancestry: Request-scoped rows; a read is recorded here when given.
    """
    if ancestry is not None and conversation_id in ancestry:
        return ancestry[conversation_id]
    if label_keys is None:
        conversation = conversation_store.get_conversation(conversation_id)
    else:
        conversation = conversation_store.get_conversation(conversation_id, label_keys=label_keys)
    if ancestry is not None:
        ancestry[conversation_id] = conversation
    return conversation


def routing_host_session(
    conv: Conversation,
    conversation_store: ConversationStore,
    *,
    max_ancestor_reads: int = 16,
    label_keys: tuple[str, ...] | None = None,
    ancestry: dict[str, Conversation | None] | None = None,
) -> Conversation | None:
    """Return the session owning the routing host and its workspace together.

    :param label_keys: Labels to load for each ancestor read; ``None`` loads all.
        Pass :data:`ROUTING_LABEL_KEYS` when only the host and workspace are needed.
    :param ancestry: Already loaded rows with at least :data:`ROUTING_LABEL_KEYS`.
    """
    if conv.host_id is not None:
        return conv
    reads = 0
    visited = {conv.id}
    current = conv
    root_id = None
    while True:
        is_side_chat = current.kind == "default" and current.labels.get(SIDE_CHAT_LABEL_KEY) == "1"
        if current.kind == "sub_agent":
            ancestor_id = current.parent_conversation_id
            root_id = current.root_conversation_id
        elif is_side_chat:
            ancestor_id = current.labels.get(SIDE_CHAT_SOURCE_LABEL_KEY)
        else:
            break
        if ancestor_id is None or ancestor_id in visited:
            break
        if reads >= max_ancestor_reads:
            return None
        # Reserve the final read for a known root in deep sub-agent chains.
        if (
            reads + 1 == max_ancestor_reads
            and root_id not in (None, ancestor_id)
            and root_id not in visited
        ):
            break
        reads += 1
        visited.add(ancestor_id)
        ancestor = read_conversation_once(
            conversation_store, ancestor_id, label_keys, ancestry=ancestry
        )
        if ancestor is None:
            break
        if (
            is_side_chat
            and current.runner_id is not None
            and current.runner_id != ancestor.runner_id
        ):
            return None
        if ancestor.host_id is not None:
            return ancestor
        current = ancestor

    # Retain the root fallback when an intermediate parent is missing or cyclic.
    if root_id is not None and root_id not in visited:
        if reads >= max_ancestor_reads:
            return None
        root = read_conversation_once(conversation_store, root_id, label_keys, ancestry=ancestry)
        if root is not None:
            return root if root.host_id is not None else None
    return None


class RunnerRouter:
    """
    Select runners from the live tunnel registry.

    :param registry: In-memory tunnel registry populated by
        ``WS /v1/runners/{runner_id}/tunnel``.
    :param conversation_store: Store used to read
        ``conversations.runner_id`` affinity.
    :param host_registry: Per-replica host-tunnel registry. Tells a
        wrong-replica miss (host not on this replica → ``WRONG_REPLICA``,
        re-addressable without the key) from a genuinely offline runner
        (``RUNNER_UNAVAILABLE``). See :meth:`_runner_absent_code`. ``None``
        (single-replica / host support not wired) keeps every miss
        ``RUNNER_UNAVAILABLE``.
    :param host_store: Cross-replica host liveness. Paired with
        ``host_registry``: a miss is ``WRONG_REPLICA`` only when the host
        is absent here but live somewhere (``is_online``). Without it, a host
        that just disconnected (reaped from the local registry, dead
        everywhere) would be mislabeled re-addressable instead of
        ``RUNNER_UNAVAILABLE``. ``None`` falls back to the registry-only check.
    """

    def __init__(
        self,
        *,
        registry: TunnelRegistry,
        conversation_store: ConversationStore,
        host_registry: HostRegistry | None = None,
        host_store: HostStore | None = None,
        agent_store: AgentStore | None = None,
        agent_cache: AgentCache | None = None,
    ) -> None:
        self._registry = registry
        self._conversation_store = conversation_store
        self._host_registry = host_registry
        self._host_store = host_store
        self._agent_store = agent_store
        self._agent_cache = agent_cache
        self._clients: dict[str, httpx.AsyncClient] = {}
        self._lock = threading.RLock()

    def client_for_conversation(self, *, conversation_id: str, harness: str) -> RoutedRunner:
        """
        Return the runner client for a harness-backed conversation turn.

        Dispatch is a read-only operation for runner affinity. The
        session must already have ``conversations.runner_id`` set by
        ``PATCH /v1/sessions/{id}``; dispatch never picks or persists
        a runner itself.

        :param conversation_id: Conversation id, e.g.
            ``"conv_0123456789abcdef"``.
        :param harness: Harness kind requested by the agent spec,
            e.g. ``"codex"``.
        :returns: Selected runner id and client.
        :raises OmnigentError: If the conversation has no runner
            binding, the bound runner is offline, or the runner
            cannot serve the requested harness.
        """
        conv = self._conversation_store.get_conversation(conversation_id)
        if conv is None:
            raise OmnigentError("conversation not found", code=ErrorCode.NOT_FOUND)
        if conv.runner_id:
            self.require_runtime_support(conv)
            return self._routed_pinned_runner(conv, conv.runner_id, harness=harness)
        raise OmnigentError(
            f"conversation {conversation_id!r} is not bound to a runner; "
            "resume the session to bind a registered runner",
            code=ErrorCode.CONFLICT,
        )

    def client_for_session_resources(
        self,
        conversation_id: str,
        *,
        conversation: Conversation | None = None,
        agents_by_id: Mapping[str, Agent] | None = None,
    ) -> RoutedRunner:
        """
        Return a runner client for session resource access.

        Resource APIs use the same session affinity as dispatch. The
        session must already have ``conversations.runner_id`` set by
        ``PATCH /v1/sessions/{id}``; resource access never selects or
        persists a runner itself.

        :param conversation_id: Conversation/session id, e.g.
            ``"conv_0123456789abcdef"``.
        :param conversation: An already-loaded conversation. Callers that
            just authorized the session can pass it to avoid another read.
        :returns: Selected runner id and client.
        :raises OmnigentError: If the conversation is missing, the
            pinned runner is offline, or no online runner is available.
        """
        return self._client_for_session(
            conversation_id,
            conversation=conversation,
            purpose="resources",
            agents_by_id=agents_by_id,
        )

    def client_for_session_snapshot(
        self, conversation_id: str, *, conversation: Conversation
    ) -> RoutedRunner:
        """Probe the local runner without looking up a retry address on a miss."""
        return self._client_for_session(
            conversation_id, conversation=conversation, purpose="snapshot"
        )

    def client_for_session_control(
        self,
        conversation_id: str,
        *,
        conversation: Conversation | None = None,
        label_keys: tuple[str, ...] | None = None,
        ancestry: dict[str, Conversation | None] | None = None,
    ) -> RoutedRunner:
        """Route control and observation without admitting execution."""
        return self._client_for_session(
            conversation_id,
            conversation=conversation,
            purpose="control",
            label_keys=label_keys,
            ancestry=ancestry,
        )

    def _client_for_session(
        self,
        conversation_id: str,
        *,
        conversation: Conversation | None,
        purpose: Literal["resources", "snapshot", "control"],
        label_keys: tuple[str, ...] | None = None,
        ancestry: dict[str, Conversation | None] | None = None,
        agents_by_id: Mapping[str, Agent] | None = None,
    ) -> RoutedRunner:
        conv = conversation
        if conv is not None and conv.id != conversation_id:
            raise ValueError(
                f"conversation id mismatch: expected {conversation_id!r}, got {conv.id!r}"
            )
        if conv is None:
            conv = read_conversation_once(self._conversation_store, conversation_id, label_keys)
        if conv is None:
            raise OmnigentError("conversation not found", code=ErrorCode.NOT_FOUND)
        if conv.runner_id:
            session = self._registry.get(conv.runner_id)
            if session is None:
                if purpose == "snapshot":
                    # Either miss uses the persisted snapshot. Resolving a retry
                    # address can read the entire parent chain and the host.
                    raise LookupError("no local runner for snapshot")
                raise self._runner_absent_error(
                    conv,
                    conv.runner_id,
                    f"runner {conv.runner_id!r} is offline for conversation {conversation_id!r}",
                    label_keys=label_keys,
                    ancestry=ancestry,
                )
            if purpose != "control":
                if agents_by_id is None:
                    self.require_runtime_support(conv)
                else:
                    self.require_runtime_support(conv, agents_by_id=agents_by_id)
            return RoutedRunner(
                runner_id=conv.runner_id,
                client=self._client_for_runner(conv.runner_id),
            )

        raise OmnigentError(
            f"conversation {conversation_id!r} is not bound to a runner; "
            "resume the session to bind a registered runner",
            code=ErrorCode.CONFLICT,
        )

    def client_for_existing_conversation(
        self, conversation_id: str, *, conversation: Conversation | None = None
    ) -> RoutedRunner | None:
        """
        Return the pinned runner client for an already-started conversation.

        Used by terminal attachment and background requests that
        know the conversation but do not know the
        harness kind. Unpinned or missing conversations return
        ``None`` so callers can fall back to local test/in-process
        behavior.

        :param conversation_id: Conversation id, e.g.
            ``"conv_0123456789abcdef"``.
        :param conversation: An already-authorized conversation, when available.
        :returns: A routed runner when the conversation is pinned;
            ``None`` when it is not pinned or not found.
        :raises OmnigentError: If the pinned runner is offline.
        """
        if conversation is not None and conversation.id != conversation_id:
            raise ValueError(
                f"conversation id mismatch: expected {conversation_id!r}, got {conversation.id!r}"
            )
        conv = conversation or self._conversation_store.get_conversation(conversation_id)
        if conv is None or not conv.runner_id:
            return None
        session = self._registry.get(conv.runner_id)
        if session is None:
            raise self._runner_absent_error(
                conv,
                conv.runner_id,
                f"runner {conv.runner_id!r} is offline for conversation {conversation_id!r}",
            )
        self.require_runtime_support(conv)
        return RoutedRunner(
            runner_id=conv.runner_id,
            client=self._client_for_runner(conv.runner_id),
        )

    def runner_is_online(self, runner_id: str) -> bool:
        """
        Return whether *runner_id* is currently connected.

        :param runner_id: Runner UUID, e.g.
            ``"runner_0123456789abcdef"``.
        :returns: ``True`` when the registry has a live session.
        """
        return self._registry.get(runner_id) is not None

    def runner_has_capability(self, runner_id: str, capability: str) -> bool:
        """
        Return whether connected runner *runner_id* advertised *capability*.

        :param runner_id: Runner UUID, e.g. ``"runner_0123456789abcdef"``.
        :param capability: Hello capability token, e.g. ``"mcp_registry"``.
        :returns: ``False`` when the runner is offline or lacks the token.
        """
        connection = self._registry.get(runner_id)
        return connection is not None and capability in connection.hello.capabilities

    def require_runtime_support(
        self, conversation: Conversation, *, agents_by_id: Mapping[str, Agent] | None = None
    ) -> None:
        """Validate the connected runner before sending it a restricted agent."""
        connection = self._registry.get(conversation.runner_id) if conversation.runner_id else None
        if connection is None or self._agent_store is None or self._agent_cache is None:
            return
        from omnigent.server.runtime_compatibility import require_session_runtime_support

        require_session_runtime_support(
            conversation,
            connection.hello.capabilities,
            component="runner",
            agent_store=self._agent_store,
            agent_cache=self._agent_cache,
            agents_by_id=agents_by_id,
        )

    async def wait_for_runner(self, runner_id: str, *, timeout_s: float) -> bool:
        """
        Wait until *runner_id* has a live tunnel or *timeout_s* elapses.

        :param runner_id: Runner UUID, e.g.
            ``"runner_0123456789abcdef"``.
        :param timeout_s: Maximum seconds to wait, e.g. ``30.0``.
        :returns: ``True`` when the runner is connected when the wait ends.
        """
        return await self._registry.wait_for_runner(runner_id, timeout_s=timeout_s) is not None

    def runner_owner(self, runner_id: str) -> str | None:
        """
        Return the authenticated owner of *runner_id*, or ``None``.

        Delegates to the tunnel registry. Returns ``None`` when the
        runner is offline or was registered without an owner (single-
        user / no-auth mode).

        :param runner_id: Runner UUID, e.g.
            ``"runner_0123456789abcdef"``.
        :returns: Owner user id, or ``None``.
        """
        return self._registry.runner_owner(runner_id)

    async def aclose(self) -> None:
        """
        Close cached runner clients.

        :returns: None.
        """
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for client in clients:
            await client.aclose()

    def _routed_pinned_runner(
        self, conv: Conversation, runner_id: str, *, harness: str
    ) -> RoutedRunner:
        """
        Return a routed runner after validating hard affinity.

        :param conv: Conversation pinned to *runner_id*. Its routing host (see
            :func:`routing_host_id`) classifies an offline runner as
            wrong-replica vs genuinely gone on a miss; see
            :meth:`_runner_absent_code`.
        :param runner_id: Pinned runner UUID (``conv.runner_id``).
        :param harness: Harness kind requested by the agent spec.
        :returns: Selected runner id and client.
        :raises OmnigentError: If the runner is offline or
            lacks the requested harness capability.
        """
        session = self._registry.get(runner_id)
        if session is None:
            raise self._runner_absent_error(
                conv,
                runner_id,
                f"runner {runner_id!r} is offline; resume the session to bind a registered runner",
            )
        if not _runner_supports_harness(session, harness):
            raise OmnigentError(
                f"runner {runner_id!r} does not support harness {harness!r}",
                code=ErrorCode.RUNNER_CAPABILITY_MISMATCH,
            )
        return RoutedRunner(runner_id=runner_id, client=self._client_for_runner(runner_id))

    def _runner_absent_error(
        self,
        conv: Conversation,
        runner_id: str,
        offline_message: str,
        *,
        label_keys: tuple[str, ...] | None = None,
        ancestry: dict[str, Conversation | None] | None = None,
    ) -> OmnigentError:
        """
        Return the error for a bound runner whose tunnel is not on this replica.

        :param conv: The conversation bound to *runner_id*; its routing host
            classifies the miss (see :meth:`_runner_absent_code`).
        :param runner_id: The bound runner, e.g. ``"runner_0123456789abcdef"``.
        :param offline_message: The message when the runner is genuinely offline.
        :returns: A :class:`WrongReplicaError` naming the routing host, or a
            ``RUNNER_UNAVAILABLE`` error with *offline_message*.
        """
        owner = routing_host_session(
            conv, self._conversation_store, label_keys=label_keys, ancestry=ancestry
        )
        host_id = owner.host_id if owner is not None else None
        code = self._runner_absent_code(host_id)
        if host_id and code == ErrorCode.WRONG_REPLICA:
            return WrongReplicaError(
                f"runner {runner_id!r} is on another replica", host_id=host_id
            )
        return OmnigentError(offline_message, code=code)

    def _runner_absent_code(self, host_id: str | None) -> str:
        """
        Classify a "bound runner, but its tunnel isn't on this replica" miss.

        A runner registers its tunnel on the same replica as its host, so
        when a bound runner's tunnel is absent here, the host tells the two
        failure modes apart:

        - host set, absent from this replica's ``HostRegistry``, and still
          live elsewhere (``host_store.is_online``) → wrong replica. Return
          :data:`~ErrorCode.WRONG_REPLICA` so the client re-addresses with the
          slice key the response names.
        - otherwise (no host, no registry/store wired, host is on this
          replica, or host not live anywhere) → genuinely offline. Return
          :data:`~ErrorCode.RUNNER_UNAVAILABLE`.

        Both signals are needed: the local registry answers "is the host on
        THIS replica"; the store answers "is it alive at all". Without the
        liveness check, a host that just disconnected (reaped locally, dead
        everywhere) would be mislabeled ``WRONG_REPLICA`` and trigger a
        pointless re-address. This mirrors the HTTP wrong-replica guards
        (send / stream / create). With no store wired, fall back to the
        registry-only check — single-replica setups never misroute.

        :param host_id: The session's routing host id (its own ``host_id``, or
            a shared runner's source host — see :func:`routing_host_id`),
            or ``None`` for a hostless local runner, which is always genuinely
            offline when its tunnel drops.
        :returns: The error code string to raise.
        """
        if (
            host_id
            and self._host_registry is not None
            and self._host_registry.get(host_id) is None
        ):
            # Absent locally: wrong replica only if the host is live elsewhere.
            # No store wired → no liveness to consult, so keep the registry-only
            # behavior (treat as wrong replica).
            if self._host_store is None or self._host_store.is_online(host_id):
                return ErrorCode.WRONG_REPLICA
        return ErrorCode.RUNNER_UNAVAILABLE

    def host_is_on_another_replica(self, host_id: str) -> bool:
        """Return whether a live host is absent from this replica.

        Host-scoped routes use this before consulting replica-local metadata,
        so a misrouted request can be retried instead of using stale defaults.
        """
        return self._runner_absent_code(host_id) == ErrorCode.WRONG_REPLICA

    def _client_for_runner(self, runner_id: str) -> httpx.AsyncClient:
        """
        Return a cached tunnel-backed client for *runner_id*.

        :param runner_id: Runner UUID, e.g.
            ``"runner_0123456789abcdef"``.
        :returns: ``httpx.AsyncClient`` using
            :class:`WSTunnelTransport`.
        """
        with self._lock:
            client = self._clients.get(runner_id)
            if client is None:
                client = httpx.AsyncClient(
                    event_hooks={"request": [add_scheduled_run_header]},
                    transport=WSTunnelTransport(self._registry, runner_id),
                    base_url="http://runner",
                    timeout=httpx.Timeout(5.0, read=None),
                )
                # The global httpx instrumentation can't see this client's
                # custom WSTunnelTransport, so instrument the instance
                # directly — otherwise server→runner forwards carry no
                # traceparent and the runner roots a disconnected trace.
                telemetry.instrument_httpx_client(client)
                self._clients[runner_id] = client
            return client


def _runner_supports_harness(session: RunnerSession, harness: str) -> bool:
    """
    Return whether a runner advertised support for *harness*.

    :param session: Live runner session from the tunnel registry.
    :param harness: Harness kind requested by the agent spec,
        e.g. ``"claude-sdk"``.
    :returns: ``True`` when the runner hello frame includes the
        harness kind.
    """
    canonical = canonicalize_harness(harness) or harness
    return canonical in session.hello.harnesses or harness in session.hello.harnesses
