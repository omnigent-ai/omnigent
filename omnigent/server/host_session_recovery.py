"""Respond to a ready host's request to restore its interrupted sessions."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation, ConversationItem
from omnigent.server.feature_flags import DeploymentGate, deployment_gate_enabled
from omnigent.server.runner_session_init import SESSION_HANDSHAKE_DEADLINE_S
from omnigent.server.schemas import ErrorDetail
from omnigent.session_recovery import (
    MAX_RECOVERY_ATTEMPTS,
    RECOVERY_ATTEMPT_S,
    RECOVERY_MAX_AGE_S,
    RECOVERY_NOTICE,
    RECOVERY_PROMPT,
    RECOVERY_RETRY_S,
    SessionRecovery,
)
from omnigent.stores.conversation_store import STARTUP_LABEL, runner_seen_is_fresh
from omnigent.util.session_lifecycle import is_session_closed

if TYPE_CHECKING:
    from omnigent.runner.routing import RunnerRouter
    from omnigent.server.host_registry import HostConnection, HostRegistry
    from omnigent.server.managed_hosts import ManagedSandboxDeployment
    from omnigent.server.runner_session_init import RunnerSessionInitializer
    from omnigent.server.startup_inputs import ManagedStartupInputs
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.host_store import HostStore

_logger = logging.getLogger(__name__)

# (workspace_id, session_id) or (workspace_id, host_id); ids are unique per workspace.
_Scope = tuple[int, str]

# Queued-input consumers per host connection; each delivers one session at a time.
HOST_RESUME_CONCURRENCY = 4
# Sessions waiting for a consumer per connection; a recovery pass waits for room past this.
HOST_RESUME_PENDING_LIMIT = 2 * HOST_RESUME_CONCURRENCY
# How long a pass waits for room; the host resends its recovery request at this interval.
HOST_RESUME_ROOM_WAIT_S = RECOVERY_RETRY_S


@dataclass(eq=False)
class _HostDeliveries:
    """One host connection's queued-input deliveries: pending sessions and their consumers."""

    connection: HostConnection
    pending: deque[tuple[_Scope, str, ConversationItem]] = field(default_factory=deque)
    consumers: set[asyncio.Task[None]] = field(default_factory=set)
    # Set when a consumer takes a pending session or pending input is dropped.
    room: asyncio.Event = field(default_factory=asyncio.Event)
    # Set when a room wait timed out; until a consumer takes a session, passes skip ahead.
    stalled: bool = False


def turn_evidence_host_id(conv: Conversation, runner_id: str) -> str | None:
    """
    The host whose recovery keeps *conv*'s turn evidence, if any.

    :returns: ``conv.host_id`` for a top-level host session on *runner_id*, else ``None``.
    """
    if conv.runner_id != runner_id or conv.parent_conversation_id is not None:
        return None
    return conv.host_id or None


def record_turn(
    store: ConversationStore,
    session_id: str,
    runner_id: str | None,
    response_id: str | None,
    *,
    finished: bool,
    conversation: Conversation | None = None,
) -> None:
    """
    Keep turn evidence under the input lock, independently of recovery admission.

    :param conversation: The session's row when the caller has just read it.
    """
    if not store.supports_session_recovery or not runner_id:
        return
    conv = conversation if conversation is not None else store.get_conversation(session_id)
    if conv is None or (host_id := turn_evidence_host_id(conv, runner_id)) is None:
        return
    if finished:
        _stop_recovery(store, conv, only_pending=True, response_id=response_id)
        return
    if not response_id:
        return
    previous = store.get_session_recovery(session_id)
    if previous is None:
        state = SessionRecovery(
            host_id, runner_id, now_epoch(), phase="active", response_id=response_id
        )
    elif previous.phase in {"dispatching", "submitted"}:
        state = replace(previous, phase="submitted", response_id=response_id)
    elif (
        previous.phase == "stopped"
        and previous.host_id == host_id
        and previous.runner_id == runner_id
        and response_id != previous.response_id
    ):
        # A new native start needs its matching input before it can authorize recovery.
        state = replace(previous, next_response_id=response_id, interrupted_at=now_epoch())
    else:
        return
    if state == previous:
        return
    store.replace_session_recovery(session_id, previous, state, expected_conversation=conv)


def _record_interruption(
    store: ConversationStore, conv: Conversation, *, interrupted_at: int | None = None
) -> None:
    """Retain interruption intent even when orphan settlement later clears status."""
    from omnigent.server.child_session_recovery import _restorable

    if (
        not conv.host_id
        or not conv.runner_id
        or conv.parent_conversation_id is not None
        or not _restorable(conv)
        or conv.pending_elicitation_count
        or conv.live_status == "waiting"
        or (
            conv.live_status == "failed"
            and conv.labels.get("omnigent.last_task_error_code")
            not in {"runner_disconnected", "runner_interrupted"}
        )
    ):
        return
    previous = store.get_session_recovery(conv.id)
    if (
        previous is None
        or previous.host_id != conv.host_id
        or previous.runner_id != conv.runner_id
    ):
        return
    if previous.phase == "active":
        if interrupted_at is None:
            interrupted_at = (
                conv.runner_last_seen
                if conv.live_status != "failed"
                else store.get_session_interruption_time(conv.id)
            )
        # Disconnect cleanup can clear liveness; witnessed turn start bounds its age.
        if interrupted_at is None:
            interrupted_at = previous.interrupted_at
        recovery = replace(previous, phase="pending", interrupted_at=interrupted_at)
    elif previous.phase == "submitted" and previous.runner_id == conv.runner_id:
        recovery = replace(previous, phase="pending", attempt_id=None)
    else:
        return
    store.replace_session_recovery(conv.id, previous, recovery, expected_conversation=conv)


def _stop_recovery(
    store: ConversationStore,
    conv: Conversation,
    *,
    only_pending: bool = False,
    response_id: str | None = None,
) -> None:
    """Fence one episode without superseding newly accepted input."""
    if conv.host_id is None or conv.runner_id is None:
        return
    previous = store.get_session_recovery(conv.id)
    if (previous is None and only_pending) or (
        response_id is not None
        and (
            previous is None or response_id != (previous.next_response_id or previous.response_id)
        )
    ):
        return
    while True:
        stopped = replace(
            previous or SessionRecovery(conv.host_id, conv.runner_id, now_epoch()),
            phase="stopped",
            response_id=(previous.next_response_id or previous.response_id) if previous else None,
            next_response_id=None,
        )
        # Already fenced at this response: rewriting the same row changes nothing.
        if stopped == previous:
            return
        # Accepted input clears the episode atomically; output must not defeat its fence.
        if store.replace_session_recovery(
            conv.id, previous, stopped, expected_conversation=conv if previous is None else None
        ):
            return
        # Stores without this optional contract must keep their normal Stop path.
        current = store.get_session_recovery(conv.id)
        if current is None or current == previous:
            return
        if previous is None:
            latest = store.get_conversation(conv.id)
            if latest is None or latest.next_position != conv.next_position:
                return
        elif (current.next_response_id or current.response_id) != (
            previous.next_response_id or previous.response_id
        ) or current.host_id != previous.host_id:
            return
        previous = current


class HostSessionRecoverer:
    """One bounded pass per host request; never provisions or wakes compute."""

    def __init__(
        self,
        store: ConversationStore,
        hosts: HostRegistry,
        host_store: HostStore,
        runners: RunnerRouter,
        initializer: RunnerSessionInitializer,
        sandbox_config: ManagedSandboxDeployment | None = None,
        *,
        deployment_gate: DeploymentGate = False,
        recovery_prompt: str | None = None,
        startup_inputs: ManagedStartupInputs | None = None,
        app: Any = None,
    ) -> None:
        self.store = store
        self.hosts = hosts
        self.host_store = host_store
        self.runners = runners
        self.initializer = initializer
        self.sandbox_config = sandbox_config
        self.deployment_gate = deployment_gate
        self.recovery_prompt = recovery_prompt
        # Saved-input service and app: queued input is delivered through the send path.
        self.startup_inputs = startup_inputs
        self.app = app
        self._retirement_tasks: set[asyncio.Task[None]] = set()
        self._shut_down = False
        # Sessions with a queued or in-flight delivery, so a later pass skips them.
        self._queued: set[_Scope] = set()
        # Keyed by id(connection); each entry holds its connection, so the id stays unique.
        self._deliveries: dict[int, _HostDeliveries] = {}
        # Delivery keys per (workspace, host), so a pass finds its predecessors directly.
        self._host_deliveries: dict[_Scope, set[int]] = {}
        self._validate_prompt(recovery_prompt)
        for config in sandbox_config.configs if sandbox_config is not None else ():
            settings = (config.host_config or {}).get("host", {})
            if not isinstance(settings, dict):
                continue
            prompt = settings.get("recovery_prompt")
            self._validate_prompt(prompt)

    @staticmethod
    def _validate_prompt(prompt: object) -> None:
        if prompt is not None and (
            not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 8000
        ):
            raise ValueError("recovery_prompt must contain 1 to 8000 characters")

    def prompt(self, host_id: str | None) -> str:
        """Resolve administrator policy without waking or changing the host."""
        custom = self.recovery_prompt
        host = self.host_store.get_host(host_id) if host_id else None
        if host is not None and host.sandbox_provider and self.sandbox_config is not None:
            config = self.sandbox_config.for_provider(host.sandbox_provider)
            settings = (config.host_config or {}).get("host", {}) if config is not None else {}
            if isinstance(settings, dict):
                custom = settings.get("recovery_prompt", custom)
        return (
            f"{RECOVERY_NOTICE}\n{custom.strip()}" if isinstance(custom, str) else RECOVERY_PROMPT
        )

    def enabled(self, host_id: str | None) -> bool:
        if (
            not self.store.supports_session_recovery
            or not host_id
            or not deployment_gate_enabled(self.deployment_gate, "host_session_recovery")
        ):
            return False
        connection = self.hosts.get(host_id)
        if connection is None or connection.hello.recover_interrupted_sessions is not True:
            return False
        host = self.host_store.get_host(host_id)
        return host is not None and host.deleted_at is None and host.user_id == connection.owner

    def record_interruption(
        self, conv: Conversation, *, interrupted_at: int | None = None
    ) -> None:
        if self.store.supports_session_recovery:
            _record_interruption(self.store, conv, interrupted_at=interrupted_at)

    def record_turn(
        self,
        session_id: str,
        runner_id: str | None,
        response_id: str | None,
        *,
        finished: bool,
        conversation: Conversation | None = None,
    ) -> None:
        record_turn(
            self.store,
            session_id,
            runner_id,
            response_id,
            finished=finished,
            conversation=conversation,
        )

    def stop_recovery(self, conv: Conversation, *, only_pending: bool = False) -> None:
        if self.store.supports_session_recovery:
            _stop_recovery(self.store, conv, only_pending=only_pending)

    def admit_turn(self, session_id: str, recovery_id: str) -> bool:
        """Revalidate durable authorization after runner setup, before starting work."""
        if not deployment_gate_enabled(self.deployment_gate, "host_session_recovery"):
            return False
        recovery = self.store.get_session_recovery(session_id)
        if (
            recovery is None
            or recovery.phase != "dispatching"
            or recovery.attempt_id != recovery_id
            or recovery.launch_runner_id != recovery.runner_id
            or recovery.retry_at <= now_epoch()
            or now_epoch() - recovery.interrupted_at > RECOVERY_MAX_AGE_S
        ):
            return False
        # A callback may reach another replica; the durable dispatch carries
        # admission from the replica holding the authenticated host connection.
        if self.hosts.get(recovery.host_id) is not None and not self.enabled(recovery.host_id):
            return False
        return self.store.admit_session_recovery(session_id, recovery)

    def schedule_retirement(self, connection: HostConnection) -> None:
        """Keep opt-out bookkeeping independent of normal host connection handling."""

        async def retire() -> None:
            try:
                await self.retire_disabled(connection)
            except Exception:
                _logger.exception("Host recovery retirement failed for %s", connection.host_id)

        task = asyncio.create_task(retire(), name=f"host-recovery-retire-{connection.host_id}")
        self._retirement_tasks.add(task)
        task.add_done_callback(self._retirement_tasks.discard)

    async def shutdown(self) -> None:
        """Drain connection bookkeeping when the server stops."""
        self._shut_down = True
        tasks = list(self._retirement_tasks)
        for task in tasks:
            task.cancel()
        tasks += self._cancel_deliveries()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def stop_connection_deliveries(
        self, connection: HostConnection, *, unclaimed_only: bool = False
    ) -> None:
        """Cancel and join one connection's queued deliveries; its successor's are untouched.

        With ``unclaimed_only``, a send whose input is already claimed keeps running; cancelling
        it mid-dispatch would leave the message unconfirmed.
        """
        await asyncio.gather(
            *self._cancel_deliveries(connection, unclaimed_only=unclaimed_only),
            return_exceptions=True,
        )

    async def retire_disabled(self, connection: HostConnection) -> None:
        """Opting out closes existing episodes without storing a host preference."""
        # Gate-off is enforced per connection: its consumers and claims re-read the gate live.
        await self.stop_connection_deliveries(connection, unclaimed_only=True)
        host = await asyncio.to_thread(self.host_store.get_host, connection.host_id)
        if await asyncio.to_thread(self.enabled, connection.host_id):
            return
        # An opted-out successor must not inherit a replaced connection's queued input.
        await self._stop_predecessor_deliveries(connection)
        if (
            not self.store.supports_session_recovery
            or host is None
            or host.user_id != connection.owner
        ):
            return
        after = None
        while self.hosts.get(connection.host_id) is connection:
            ids = await asyncio.to_thread(
                self.store.list_host_conversation_ids, connection.host_id, after=after
            )
            for session_id in ids:
                if self.hosts.get(connection.host_id) is not connection:
                    return
                previous = await asyncio.to_thread(self.store.get_session_recovery, session_id)
                if previous is not None and previous.phase not in {"stopped", "failed"}:
                    await asyncio.to_thread(
                        self.store.replace_session_recovery,
                        session_id,
                        previous,
                        replace(previous, phase="stopped"),
                    )
            if len(ids) < 32:
                return
            after = ids[-1]

    async def _stop_predecessor_deliveries(self, connection: HostConnection) -> None:
        """Stop the unclaimed deliveries of connections this one replaced on the same host."""
        # A stale pass must not stop the live successor's deliveries.
        if self.hosts.get(connection.host_id) is not connection:
            return
        predecessors = [
            self._deliveries[key].connection
            for key in self._host_deliveries.get((connection.workspace_id, connection.host_id), ())
            if key != id(connection)
        ]
        for predecessor in predecessors:
            await self.stop_connection_deliveries(predecessor, unclaimed_only=True)

    async def recover(self, connection: HostConnection, live_runners: list[str]) -> None:
        host = await asyncio.to_thread(self.host_store.get_host, connection.host_id)
        if (
            not await asyncio.to_thread(self.enabled, connection.host_id)
            or not connection.hello.recover_interrupted_sessions
            or host is None
            or host.deleted_at is not None
            or host.user_id != connection.owner
        ):
            await self.retire_disabled(connection)
            return
        # A successor takes over queued inputs; each predecessor's unsent deliveries stop first.
        await self._stop_predecessor_deliveries(connection)
        after = None
        while self.hosts.get(connection.host_id) is connection:
            ids = await asyncio.to_thread(
                self.store.list_host_conversation_ids, connection.host_id, after=after
            )
            for session_id in ids:
                if self.hosts.get(connection.host_id) is not connection:
                    return
                try:
                    await self._recover_session(connection, session_id, live_runners)
                except Exception:
                    _logger.exception("Host session recovery failed for %s", session_id)
            if len(ids) < 32:
                return
            after = ids[-1]

    async def _recover_session(
        self, connection: HostConnection, session_id: str, live_runners: list[str]
    ) -> None:
        from omnigent.server.child_session_recovery import _restorable
        from omnigent.server.routes.sessions import (
            _launch_runner_on_host,
            _query_host_runner_status,
        )

        if self.hosts.get(connection.host_id) is not connection or not await asyncio.to_thread(
            self.enabled, connection.host_id
        ):
            return
        conv = await asyncio.to_thread(self.store.get_conversation, session_id)
        if (
            conv is None
            or conv.host_id != connection.host_id
            or conv.parent_conversation_id is not None
            or not _restorable(conv)
            or conv.pending_elicitation_count
            or conv.live_status == "waiting"
            or is_session_closed(conv.labels, conv.title)
        ):
            return
        owner = await asyncio.to_thread(self.store.get_session_owner, session_id, owner_only=True)
        if owner is not None and owner != connection.owner:
            return
        queued = await asyncio.to_thread(self.store.list_pending_inputs, session_id)
        if queued:
            await self._deliver_queued_input(connection, conv, queued, live_runners)
            return
        recovery = await asyncio.to_thread(self.store.get_session_recovery, session_id)
        if recovery is not None:
            if recovery.response_id is None:
                return
            if recovery.host_id != connection.host_id:
                return
            if recovery.runner_id != conv.runner_id:
                if (
                    recovery.phase != "launching"
                    or conv.runner_id is None
                    or conv.runner_id != recovery.launch_runner_id
                ):
                    return
                # Binding and intent commit separately in split-DB stores.
                # Finish a launch interrupted between those two writes.
                rebound = replace(recovery, runner_id=conv.runner_id)
                if not await asyncio.to_thread(
                    self.store.replace_session_recovery, session_id, recovery, rebound
                ):
                    return
                recovery = rebound
            if recovery.phase == "dispatching":
                if recovery.retry_at <= now_epoch():
                    await self._fail(
                        conv, recovery, "Continuation delivery could not be confirmed."
                    )
                return
        online = bool(conv.runner_id and self.runners.runner_is_online(conv.runner_id))
        if recovery is not None and recovery.phase == "launching" and online:
            await self._continue(connection, conv, recovery)
            return
        if online or runner_seen_is_fresh(conv.runner_last_seen):
            return
        if (
            recovery is not None
            and recovery.phase in {"pending", "launching", "submitted"}
            and (
                now_epoch() - recovery.interrupted_at > RECOVERY_MAX_AGE_S
                or (
                    recovery.attempts >= MAX_RECOVERY_ATTEMPTS and recovery.retry_at <= now_epoch()
                )
            )
        ):
            await self._fail(
                conv, recovery, "Automatic session recovery exhausted its retry budget."
            )
            return
        if conv.runner_id in live_runners:
            return
        if recovery is None or recovery.phase == "active":
            await asyncio.to_thread(self.record_interruption, conv)
            recovery = await asyncio.to_thread(self.store.get_session_recovery, session_id)
        if (
            recovery is None
            or recovery.host_id != connection.host_id
            or recovery.runner_id != conv.runner_id
        ):
            return
        if recovery.phase in {"active", "failed", "stopped"} or recovery.response_id is None:
            return
        if conv.runner_id:
            status = await _query_host_runner_status(connection, self.hosts, conv.runner_id)
            if status not in {"dead", "unknown"}:
                return
        if recovery.phase == "submitted":
            await asyncio.to_thread(self.record_interruption, conv)
            recovery = await asyncio.to_thread(self.store.get_session_recovery, session_id)
            if recovery is None or recovery.phase != "pending":
                return
        now = now_epoch()
        if recovery.retry_at > now:
            return
        if (
            recovery.attempts >= MAX_RECOVERY_ATTEMPTS
            or now - recovery.interrupted_at > RECOVERY_MAX_AGE_S
        ):
            await self._fail(
                conv, recovery, "Automatic session recovery exhausted its retry budget."
            )
            return
        attempt = replace(
            recovery,
            phase="launching",
            attempts=recovery.attempts + 1,
            attempt_id=uuid4().hex,
            retry_at=now + RECOVERY_ATTEMPT_S,
            launch_runner_id=None,
        )
        if not await asyncio.to_thread(
            self.store.replace_session_recovery, session_id, recovery, attempt
        ):
            return
        try:
            async with asyncio.timeout(RECOVERY_ATTEMPT_S):
                # Reuse admission and binding tokens; do not call ensure_runner_connected,
                # whose lazy wake path is allowed to mutate provider compute.
                launch = await _launch_runner_on_host(
                    conv,
                    self.store,
                    self.hosts,
                    connection,
                    recovery=attempt,
                    recovery_allowed=lambda: (
                        self.hosts.get(connection.host_id) is connection
                        and self.enabled(connection.host_id)
                    ),
                )
                current = await asyncio.to_thread(self.store.get_session_recovery, session_id)
                if current is None or current.attempt_id != attempt.attempt_id:
                    return
                if current.phase != "launching":
                    return
                attempt = current
                if launch.error or launch.error_code:
                    raise RuntimeError(launch.error or launch.error_code)
                if launch.runner_id != attempt.launch_runner_id:
                    return
                while not self.runners.runner_is_online(launch.runner_id):
                    if self.hosts.get(connection.host_id) is not connection:
                        return
                    if (
                        await asyncio.to_thread(self.store.get_session_recovery, session_id)
                        != attempt
                    ):
                        return
                    await asyncio.sleep(0.25)
                fresh = await asyncio.to_thread(self.store.get_conversation, session_id)
                if (
                    fresh is None
                    or fresh.host_id != connection.host_id
                    or fresh.runner_id != launch.runner_id
                    or not _restorable(fresh)
                    or fresh.pending_elicitation_count
                ):
                    return
                await self._continue(connection, fresh, attempt)
        except (TimeoutError, RuntimeError, ConnectionError) as exc:
            if not await asyncio.to_thread(self.enabled, connection.host_id):
                return
            retry = replace(
                attempt,
                phase="pending",
                retry_at=now_epoch() + RECOVERY_RETRY_S * 2 ** (attempt.attempts - 1),
            )
            await asyncio.to_thread(
                self.store.replace_session_recovery, session_id, attempt, retry
            )
            if attempt.attempts >= MAX_RECOVERY_ATTEMPTS:
                await self._fail(conv, retry, f"Automatic session recovery stopped: {exc}")

    def _delivering(self, key: _Scope) -> bool:
        return key in self._queued

    def _cancel_deliveries(
        self, connection: HostConnection | None = None, *, unclaimed_only: bool = False
    ) -> list[asyncio.Task[None]]:
        """Drop pending sessions and cancel consumers of one connection, or every connection."""
        if connection is None:
            states = list(self._deliveries.values())
        else:
            state = self._deliveries.get(id(connection))
            states = [] if state is None else [state]
        startup = self.startup_inputs
        tasks: list[asyncio.Task[None]] = []
        for state in states:
            self._drop_pending(state)
            tasks += [
                consumer
                for consumer in state.consumers
                if not (
                    unclaimed_only and startup is not None and startup.delivery_accepted(consumer)
                )
            ]
        for task in tasks:
            task.cancel()
        return tasks

    def _drop_pending(self, state: _HostDeliveries) -> None:
        while state.pending:
            key, _, _ = state.pending.popleft()
            self._queued.discard(key)
        state.room.set()

    async def wait_for_deliveries(self) -> None:
        """Wait until the queued deliveries started so far have finished; failures are logged."""
        tasks = [
            task for state in list(self._deliveries.values()) for task in list(state.consumers)
        ]
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _deliver_queued_input(
        self,
        connection: HostConnection,
        conv: Conversation,
        queued: list[ConversationItem],
        live_runners: list[str],
    ) -> None:
        """Queue saved input for the send path once its host is back.

        A connection runs at most HOST_RESUME_CONCURRENCY consumer tasks, each delivering one
        queued session at a time, so a host with many sessions holds a bounded set of tasks.
        Past HOST_RESUME_PENDING_LIMIT waiting sessions, the pass waits for a consumer.
        A refused launch fails the input there, so later passes skip it. A submitted head
        waits for its receipt and is never sent again.
        """
        startup = self.startup_inputs
        if startup is None or self.app is None or conv.labels.get(STARTUP_LABEL) == "cancelled":
            return
        key = (connection.workspace_id, conv.id)
        if self._delivering(key):
            return
        head = next((item for item in queued if item.status != "failed"), None)
        if head is None:
            return
        if conv.runner_id and self.runners.runner_is_online(conv.runner_id):
            await startup.deliver_pending(self.app, conv.id, conv)
            return
        if head.status != "in_progress":
            return
        if conv.runner_id in live_runners or runner_seen_is_fresh(conv.runner_last_seen):
            return
        # Backpressure: the pass reads no further pages until a consumer takes a session.
        # If hung deliveries keep it full, this session waits for a later pass and the scan
        # moves on, so sessions further down still get recovered.
        while (state := self._deliveries.get(id(connection))) is not None and len(
            state.pending
        ) >= HOST_RESUME_PENDING_LIMIT:
            if state.stalled:
                return
            state.room.clear()
            try:
                async with asyncio.timeout(HOST_RESUME_ROOM_WAIT_S):
                    await state.room.wait()
            except TimeoutError:
                state.stalled = True
                return
            if (
                self._shut_down
                or connection.hello.recover_interrupted_sessions is not True
                or not deployment_gate_enabled(self.deployment_gate, "host_session_recovery")
            ):
                return
        # No await from here to the enqueue: a successor that connected during the reads above
        # has already stopped this connection's deliveries, so this one must not queue.
        if self.hosts.get(connection.host_id) is not connection:
            return
        if state is None:
            state = _HostDeliveries(connection)
            self._deliveries[id(connection)] = state
            host_key = (connection.workspace_id, connection.host_id)
            self._host_deliveries.setdefault(host_key, set()).add(id(connection))
        state.pending.append((key, conv.id, head))
        self._queued.add(key)
        self._spawn_consumer(state, startup)

    def _spawn_consumer(self, state: _HostDeliveries, startup: ManagedStartupInputs) -> None:
        # A busy consumer still counts toward the cap, so a new one starts only below it.
        if len(state.consumers) < HOST_RESUME_CONCURRENCY:
            consumer = asyncio.create_task(
                self._consume(state, startup),
                name=f"host-recovery-deliver-{state.connection.host_id}",
            )
            state.consumers.add(consumer)
            # A consumer cancelled before its first step never runs its finally.
            consumer.add_done_callback(lambda done: self._release_consumer(state, done))

    def _release_consumer(
        self, state: _HostDeliveries, consumer: asyncio.Task[Any] | None
    ) -> None:
        """Free a consumer's slot; forget the connection once it has no consumers or input.

        Input queued while the consumers wound down gets a replacement; a cancel drops it first.
        """
        if consumer not in state.consumers:
            return
        state.consumers.discard(consumer)
        connection = state.connection
        startup = self.startup_inputs
        if state.pending:
            if (
                startup is not None
                and self.hosts.get(connection.host_id) is connection
                and connection.hello.recover_interrupted_sessions is True
                and deployment_gate_enabled(self.deployment_gate, "host_session_recovery")
            ):
                self._spawn_consumer(state, startup)
                return
            self._drop_pending(state)
        if not state.consumers and self._deliveries.get(id(connection)) is state:
            del self._deliveries[id(connection)]
            host_key = (connection.workspace_id, connection.host_id)
            keys = self._host_deliveries.get(host_key, set())
            keys.discard(id(connection))
            if not keys:
                self._host_deliveries.pop(host_key, None)

    async def _consume(self, state: _HostDeliveries, startup: ManagedStartupInputs) -> None:
        """Deliver this connection's queued sessions one at a time until none are left."""
        consumer = asyncio.current_task()
        try:
            while state.pending:
                key, session_id, item = state.pending.popleft()
                state.stalled = False
                state.room.set()
                try:
                    # Re-checked for every session: input from a retired connection or a closed
                    # gate stays queued, and the rest of the pending sessions are dropped too.
                    connection = state.connection
                    if self.hosts.get(connection.host_id) is not connection or not (
                        await asyncio.to_thread(self.enabled, connection.host_id)
                    ):
                        self._drop_pending(state)
                        return
                    # Also read just before each claim, since a held launch can outlive the gate.
                    await startup._deliver(
                        self.app,
                        session_id,
                        item,
                        admitted=lambda: deployment_gate_enabled(
                            self.deployment_gate, "host_session_recovery"
                        ),
                    )
                except Exception:
                    _logger.exception("Queued input delivery failed for %s", session_id)
                finally:
                    self._queued.discard(key)
        finally:
            self._release_consumer(state, consumer)

    async def _continue(
        self, connection: HostConnection, conv: Conversation, attempt: SessionRecovery
    ) -> None:
        import httpx

        assert conv.runner_id is not None
        prompt = await asyncio.to_thread(self.prompt, connection.host_id)
        if (
            self.hosts.get(connection.host_id) is not connection
            or not connection.hello.recover_interrupted_sessions
            or not await asyncio.to_thread(self.enabled, connection.host_id)
            or attempt.runner_id != conv.runner_id
            or attempt.launch_runner_id != conv.runner_id
        ):
            return
        if now_epoch() - attempt.interrupted_at > RECOVERY_MAX_AGE_S:
            await self._fail(conv, attempt, "Automatic session recovery exceeded its deadline.")
            return
        routed = await asyncio.to_thread(self.runners.client_for_existing_conversation, conv.id)
        if routed is None or routed.runner_id != conv.runner_id:
            raise ConnectionError("runner disconnected before continuation")
        from omnigent.server.child_session_recovery import _restorable

        fresh = await asyncio.to_thread(self.store.get_conversation, conv.id)
        prompt = await asyncio.to_thread(self.prompt, connection.host_id)
        if (
            fresh is None
            or not await asyncio.to_thread(self.enabled, connection.host_id)
            or self.hosts.get(connection.host_id) is not connection
            or fresh.host_id != conv.host_id
            or fresh.runner_id != conv.runner_id
            or not _restorable(fresh)
            or fresh.pending_elicitation_count
            or fresh.live_status == "waiting"
        ):
            return
        dispatch = replace(attempt, phase="dispatching", runner_id=conv.runner_id)
        if not await asyncio.to_thread(
            self.store.replace_session_recovery,
            conv.id,
            attempt,
            dispatch,
            expected_conversation=fresh,
        ):
            return
        if (
            not await asyncio.to_thread(self.enabled, connection.host_id)
            or self.hosts.get(connection.host_id) is not connection
            or await asyncio.to_thread(self.store.get_session_recovery, conv.id) != dispatch
        ):
            await asyncio.to_thread(
                self.store.replace_session_recovery,
                conv.id,
                dispatch,
                replace(dispatch, phase="stopped"),
            )
            return
        try:
            response = await self.initializer.initialize(
                conv,
                routed.client,
                timeout=SESSION_HANDSHAKE_DEADLINE_S,
                resume_interrupted_turn=True,
                recovery_id=attempt.attempt_id,
                recovery_prompt=prompt,
                trigger="host_recovery",
            )
            response.raise_for_status()
        except (httpx.HTTPError, ConnectionError):
            await self._fail(conv, dispatch, "Continuation delivery could not be confirmed.")
            return
        submitted = response.json().get("recovery_turn") == "recovery_prompt"
        await asyncio.to_thread(
            self.store.replace_session_recovery,
            conv.id,
            dispatch,
            replace(dispatch, phase="submitted" if submitted else "stopped"),
        )

    async def _fail(self, conv: Conversation, recovery: SessionRecovery, reason: str) -> None:
        from omnigent.server.routes.sessions import (
            _persist_session_status_error_labels,
            _publish_status,
        )

        if not await asyncio.to_thread(self.enabled, conv.host_id):
            return
        if not await asyncio.to_thread(
            self.store.replace_session_recovery,
            conv.id,
            recovery,
            replace(recovery, phase="failed"),
        ):
            return
        error = ErrorDetail(
            code="session_recovery_failed",
            message="Automatic resume failed. Please send a new message to continue.",
        )
        _logger.warning("Automatic resume failed for session=%s: %s", conv.id, reason)
        _publish_status(conv.id, "failed", error, failure_origin="host_session_recovery")
        await _persist_session_status_error_labels(conv.id, error, self.store)
