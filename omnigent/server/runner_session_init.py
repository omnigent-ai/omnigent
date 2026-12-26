"""Server-owned coordination for runner session initialization."""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from collections.abc import Callable, Coroutine
from contextlib import nullcontext
from contextvars import copy_context
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import httpx

from omnigent.debug_logging import debug_event, runner_log_scope
from omnigent.entities import Conversation
from omnigent.errors import (
    SESSION_AGENT_MISSING_MESSAGE,
    SUB_AGENT_UNRESOLVED_MESSAGE,
    ErrorCategory,
    ErrorCode,
    ErrorImpact,
    OmnigentError,
)
from omnigent.factory.role_launch import is_top_level_role_session
from omnigent.mcp_selection import mcp_selection_revision
from omnigent.runner.session_init_protocol import (
    SessionInitLaunch,
    build_runner_session_init_payload,
)
from omnigent.server.session_instructions import (
    SessionInstructionsRead,
    read_session_init_payload,
)
from omnigent.server.session_provenance import with_execution_source
from omnigent.update_check import _read_build_info

if TYPE_CHECKING:
    from omnigent.entities import ConversationItem
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.stores.agent_store import AgentStore
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.file_store import FileStore


def runner_inference_verified(conversation: Conversation, response: httpx.Response) -> bool:
    """Configured sessions require a runner that accepted their saved routing."""
    if conversation.inference_snapshot is None:
        return True
    if response.status_code >= 400:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("inference_config_verified") is True


_BODY_SNIPPET_MAX = 500

# Rejections that mean the runner or session is transiently gone, not a server bug.
TRANSIENT_REJECTION_STATUSES = frozenset({404, 410, 503})

# About twice the runner's 30 s harness spawn cap, so a slow but working setup is not cut off.
SESSION_HANDSHAKE_DEADLINE_S = 60.0
_INSTRUCTIONS_NOTICE_TIMEOUT_S = 10.0


def runner_response_error_body(response: httpx.Response) -> str:
    """Return a bounded error snippet from a non-2xx runner response.

    Prefers the ``error``, ``detail``, or ``message`` field when the body is
    JSON, otherwise falls back to the raw text.
    """
    try:
        payload = response.json()
        if isinstance(payload, dict):
            for key in ("error", "detail", "message"):
                val = payload.get(key)
                if isinstance(val, str) and val:
                    return val[:_BODY_SNIPPET_MAX]
    except ValueError:
        pass
    return response.text[:_BODY_SNIPPET_MAX]


# The runner's refusal names the requested sub-agent and the parent searched.
_SUB_AGENT_UNRESOLVED_DETAIL_MAX = 500


def runner_sub_agent_unresolved(
    response: httpx.Response, sub_agent_name: str | None = None
) -> OmnigentError | None:
    """
    Return the runner's refusal of an undeclared sub-agent as a typed error.

    The runner's detail names the requested sub-agent and the parent spec it
    searched, so it is kept when it is a short single line of text. Otherwise
    the message names *sub_agent_name* from the session row, if known.

    :param response: A runner ``POST /v1/sessions`` response.
    :param sub_agent_name: The session's ``sub_agent_name``, e.g. ``"worker"``.
    :returns: A ``SUB_AGENT_UNRESOLVED`` error, or ``None`` for any other
        response.
    """
    if response.status_code != 410:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("error") != ErrorCode.SUB_AGENT_UNRESOLVED:
        return None
    detail = payload.get("detail")
    if (
        isinstance(detail, str)
        and detail.strip()
        and len(detail) <= _SUB_AGENT_UNRESOLVED_DETAIL_MAX
        and detail.isprintable()
    ):
        message = detail.strip()
    elif sub_agent_name:
        message = (
            f"Sub-agent {sub_agent_name!r} is not declared in its parent agent: it was "
            "renamed, removed or never declared. Restore its definition or dispatch a "
            "declared sub-agent."
        )
    else:
        message = SUB_AGENT_UNRESOLVED_MESSAGE
    return OmnigentError(message, code=ErrorCode.SUB_AGENT_UNRESOLVED)


def is_session_agent_removed(response: httpx.Response) -> bool:
    """
    Whether *response* is the initializer skipping a session whose agent was removed.

    The runner could only reject that session, and it says so itself on the
    session's next message, so callers treat this as expected, not a failure.

    :param response: A response from :meth:`RunnerSessionInitializer.initialize`.
    :returns: ``True`` for the removed-agent response.
    """
    if response.status_code != 410:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("error") == ErrorCode.SESSION_AGENT_MISSING


_logger = logging.getLogger(__name__)


def _report_instructions_failure(
    session_id: str, notice: Callable[[], list[ConversationItem]]
) -> None:
    """Persist and broadcast on the same owned worker."""
    try:
        from omnigent.server.routes._sessions.helpers import _publish_external_conversation_item

        # session_stream.publish uses locked queues and call_soon_threadsafe.
        for item in notice():
            _publish_external_conversation_item(session_id, item)
    except Exception:
        _logger.debug("Could not record the instructions notice", exc_info=True)


async def complete_session_init(
    session_id: str,
    send: Coroutine[Any, Any, httpx.Response],
    read: SessionInstructionsRead,
    initializer: RunnerSessionInitializer | None = None,
) -> httpx.Response:
    """Handle every accepted init's read outcome under the coordinator or its request."""
    response = await send
    if read.failure_notice is not None and 200 <= response.status_code < 300:
        work = functools.partial(_report_instructions_failure, session_id, read.failure_notice)
        if initializer is None:
            from omnigent.inner._subprocess_lifecycle import to_thread_joined

            await to_thread_joined(work)
        else:
            # Keep the executor future itself; neither request cancellation nor a timeout owns it.
            future = asyncio.get_running_loop().run_in_executor(None, copy_context().run, work)
            initializer._notice_writes.add(future)
            future.add_done_callback(initializer._notice_writes.discard)
    return response


async def _await_attempt(task: asyncio.Task[httpx.Response]) -> httpx.Response:
    """Wait for a shared attempt; one retired under its caller fails as a lost connection."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if task.cancelled() and current is not None and not current.cancelling():
            # Retiring a shared attempt must not cancel its independent callers.
            raise ConnectionError("runner session initialization was cancelled") from None
        raise


async def _within_handshake_deadline(
    attempt: Coroutine[Any, Any, httpx.Response],
) -> httpx.Response:
    """Bound one shared setup attempt; an expired one fails as a lost connection."""
    try:
        async with asyncio.timeout(SESSION_HANDSHAKE_DEADLINE_S):
            return await attempt
    except TimeoutError:
        raise ConnectionError("runner session initialization timed out") from None


class RunnerSessionInitializer:
    """Share initialization readiness within one runner tunnel generation."""

    def __init__(
        self,
        registry: TunnelRegistry,
        *,
        server_version: str,
        conversation_store: ConversationStore | None = None,
        file_store: FileStore | None = None,
        agent_store: AgentStore | None = None,
        agent_cache: AgentCache | None = None,
        factory_provider: Callable[[], FactoryRuntime | None] | None = None,
    ) -> None:
        self._registry = registry
        self._server_version = server_version
        build_info = _read_build_info()
        self._diagnostic_context = {
            "server_version": server_version,
            "server_commit_sha": build_info[1] if build_info and build_info[1] else "unknown",
        }
        self._conversation_store = conversation_store
        self._file_store = file_store
        self._agent_store = agent_store
        self._agent_cache = agent_cache
        self._factory_provider = factory_provider
        self._tasks: dict[
            tuple[str, int, str, str, str | None, bool],
            asyncio.Task[httpx.Response],
        ] = {}
        self._recovery_ids: dict[tuple[str, int, str, str, str | None, bool], str] = {}
        self._notice_writes: set[asyncio.Future[None]] = set()

    def log_decision(
        self,
        conversation: Conversation,
        *,
        generation: int,
        trigger: str,
        decision: str,
        **attributes: object,
    ) -> None:
        """Record why runtime initialization starts, waits, reuses, or defers."""
        _logger.info(
            "Runner session initialization decision: %s",
            decision,
            extra=debug_event(
                "runner_session_init_decision",
                session_id=conversation.id,
                runner_id=conversation.runner_id,
                turn_id=None,
                user_id=None,
                runner_generation=generation,
                init_trigger=trigger,
                decision=decision,
                has_agent=conversation.agent_id is not None,
                archived=conversation.archived,
                **self._diagnostic_context,
                **attributes,
            ),
        )

    def generation_for(self, runner_id: str, runner_client: httpx.AsyncClient) -> int:
        """Identify the current tunnel, or the client for embedded transports."""
        connection = self._registry.get(runner_id)
        return connection.generation if connection is not None else id(runner_client)

    def require_generation(
        self, runner_id: str, runner_client: httpx.AsyncClient, generation: int
    ) -> None:
        """Prevent delayed recovery work from following a replacement tunnel."""
        if self.generation_for(runner_id, runner_client) != generation:
            raise ConnectionError("runner tunnel changed during session recovery")

    def is_initialized(self, conversation: Conversation, runner_client: httpx.AsyncClient) -> bool:
        """Whether initialization accepted this session on its current tunnel."""
        runner_id, agent_id = conversation.runner_id, conversation.agent_id
        if runner_id is None or agent_id is None:
            return False
        session_key = (
            runner_id,
            self.generation_for(runner_id, runner_client),
            conversation.id,
            agent_id,
            conversation.sub_agent_name,
        )
        for recovery in (False, True):
            task = self._tasks.get((*session_key, recovery))
            if task is None or not task.done() or task.cancelled() or task.exception() is not None:
                continue
            response = task.result()
            if 200 <= response.status_code < 300 and runner_inference_verified(
                conversation, response
            ):
                return True
        return False

    def _drop_failed(
        self, key: tuple[str, int, str, str, str | None, bool], done: asyncio.Task[httpx.Response]
    ) -> None:
        if self._tasks.get(key) is not done:
            return
        if done.cancelled() or done.exception() is not None or done.result().status_code >= 400:
            self._tasks.pop(key, None)

    async def record(
        self,
        conversation: Conversation,
        runner_client: httpx.AsyncClient,
        send: Coroutine[Any, Any, httpx.Response],
        *,
        read: SessionInstructionsRead | None = None,
    ) -> httpx.Response:
        """Await *send*, a caller's own session-init request, as this tunnel's attempt.

        Recovery on the same tunnel then joins or reuses it instead of starting another.
        The request keeps going if the caller stops waiting.
        """
        send = complete_session_init(
            conversation.id, send, read or SessionInstructionsRead(), self
        )
        runner_id, agent_id = conversation.runner_id, conversation.agent_id
        if runner_id is None or agent_id is None:
            return await send
        key = (
            runner_id,
            self.generation_for(runner_id, runner_client),
            conversation.id,
            agent_id,
            conversation.sub_agent_name,
            False,
        )
        task = asyncio.create_task(
            _within_handshake_deadline(send), name=f"runner-session-init-{uuid4().hex}"
        )
        self._tasks[key] = task
        task.add_done_callback(functools.partial(self._drop_failed, key))
        return await _await_attempt(task)

    async def initialized_on(self, conversation: Conversation, generation: int) -> bool:
        """Whether *generation* initialized this session, waiting for an attempt in flight.

        The runner keeps live state for a session it set up on its current tunnel, so a
        turn running there is live, not interrupted.
        """
        runner_id, agent_id = conversation.runner_id, conversation.agent_id
        if runner_id is None or agent_id is None:
            return False
        for recovery in (False, True):
            task = self._tasks.get(
                (
                    runner_id,
                    generation,
                    conversation.id,
                    agent_id,
                    conversation.sub_agent_name,
                    recovery,
                )
            )
            if task is None:
                continue
            try:
                response = await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
                continue
            except Exception:  # noqa: BLE001 - a failed attempt initialized nothing.
                continue
            if 200 <= response.status_code < 300 and runner_inference_verified(
                conversation, response
            ):
                return True
        return False

    async def initialize(
        self,
        conversation: Conversation,
        runner_client: httpx.AsyncClient,
        *,
        timeout: float,
        suppress_recovery_turn: bool = False,
        resume_interrupted_turn: bool = False,
        recovery_id: str | None = None,
        recovery_prompt: str | None = None,
        generation: int | None = None,
        store_slots: asyncio.Semaphore | None = None,
        trigger: str = "unspecified",
    ) -> httpx.Response:
        """Initialize once for the current connection and persisted snapshot."""
        runner_id = conversation.runner_id
        agent_id = conversation.agent_id
        if runner_id is None or agent_id is None:
            raise ValueError("runner session initialization requires runner_id and agent_id")
        if generation is None:
            generation = self.generation_for(runner_id, runner_client)
        self.require_generation(runner_id, runner_client, generation)
        connection = self._registry.get(runner_id)
        if (
            connection is not None
            and self._agent_store is not None
            and self._agent_cache is not None
        ):
            from omnigent.server.runtime_compatibility import require_session_runtime_support

            async with store_slots or nullcontext():
                await asyncio.to_thread(
                    require_session_runtime_support,
                    conversation,
                    connection.hello.capabilities,
                    component="runner",
                    agent_store=self._agent_store,
                    agent_cache=self._agent_cache,
                )
            self.require_generation(runner_id, runner_client, generation)
        key = (
            runner_id,
            generation,
            conversation.id,
            agent_id,
            conversation.sub_agent_name,
            resume_interrupted_turn,
        )
        task = self._tasks.get(key)
        agent = None
        scoped_agent = False
        if task is None and self._agent_store is not None:
            if is_top_level_role_session(conversation) and self._factory_provider is not None:
                factory = self._factory_provider()
                scoped_agent = (
                    factory is not None
                    and factory.may_be_enabled()
                    and self._agent_store is factory.agent_store
                )
            get_agent = (
                self._agent_store.get_for_factory if scoped_agent else self._agent_store.get
            )
            async with store_slots or nullcontext():
                agent = await asyncio.to_thread(get_agent, agent_id)
            if agent is None:
                self.log_decision(
                    conversation,
                    generation=generation,
                    trigger=trigger,
                    decision="skip",
                    reason="agent_removed",
                    agent_id=agent_id,
                )
                # The user removed the agent (`omnigent agent remove`). The runner
                # could only reject this init; the session reports the removal on
                # its next message, so this is expected and not worth a failure.
                return httpx.Response(
                    410,
                    json={
                        "error": ErrorCode.SESSION_AGENT_MISSING,
                        "detail": SESSION_AGENT_MISSING_MESSAGE,
                    },
                    request=httpx.Request("POST", "/v1/sessions"),
                )
            # Another caller may have started this initialization during the lookup.
            task = self._tasks.get(key)
        decision = "reuse_completed" if task is not None and task.done() else "join_in_flight"
        if task is None:
            decision = "start"
            init_attempt_id = uuid4().hex
            recovery_id = recovery_id or (
                self._recovery_ids.setdefault(key, uuid4().hex)
                if resume_interrupted_turn
                else None
            )

            async def post_session_init() -> httpx.Response:
                payload = build_runner_session_init_payload(
                    conversation,
                    server_version=self._server_version,
                    suppress_recovery_turn=suppress_recovery_turn,
                    resume_interrupted_turn=resume_interrupted_turn,
                    recovery_id=recovery_id,
                    recovery_prompt=recovery_prompt,
                    require_recovery_admission=trigger == "host_recovery",
                    # The same value the turn routes stamp, so the runner's first turn
                    # keeps the spec this init loads.
                    agent_revision=mcp_selection_revision(
                        agent.bundle_location, conversation.labels
                    )
                    if agent is not None
                    else None,
                )
                if self._conversation_store is not None and self._file_store is not None:
                    from omnigent.server.routes._sessions.helpers import (
                        _filesystem_attachment_in_history,
                        require_filesystem_attachment_runtime,
                    )

                    async with store_slots or nullcontext():
                        attachment = await asyncio.to_thread(
                            _filesystem_attachment_in_history,
                            conversation.id,
                            self._conversation_store,
                            self._file_store,
                        )
                    if attachment is not None:
                        require_filesystem_attachment_runtime(
                            host_id=None,
                            runner_id=runner_id,
                            host_registry=None,
                            tunnel_registry=self._registry,
                        )
                body, instructions_read = await read_session_init_payload(
                    payload,
                    conversation,
                    store_slots=store_slots,
                    launch=SessionInitLaunch(
                        agent=agent if scoped_agent else None,
                        agent_store=self._agent_store if scoped_agent else None,
                    ),
                )
                session_payload = await with_execution_source(
                    body,
                    conversation,
                    conversations=self._conversation_store,
                    store_slots=store_slots,
                )
                self.require_generation(runner_id, runner_client, generation)
                return await complete_session_init(
                    conversation.id,
                    self._post_initialize(
                        runner_client,
                        session_id=conversation.id,
                        runner_id=runner_id,
                        payload=session_payload,
                        timeout=timeout,
                        resume_interrupted_turn=resume_interrupted_turn,
                        suppress_recovery_turn=suppress_recovery_turn,
                        recovery_id=recovery_id,
                        generation=generation,
                        trigger=trigger,
                        init_attempt_id=init_attempt_id,
                    ),
                    instructions_read,
                    self,
                )

            task = asyncio.create_task(
                _within_handshake_deadline(post_session_init()),
                name=f"runner-session-init-{init_attempt_id}",
            )
            self._tasks[key] = task
            task.add_done_callback(functools.partial(self._drop_failed, key))
        self.log_decision(
            conversation,
            generation=generation,
            trigger=trigger,
            decision=decision,
            init_attempt_id=task.get_name().removeprefix("runner-session-init-"),
        )
        try:
            response = await _await_attempt(task)
        except Exception:
            if self._tasks.get(key) is task:
                self._tasks.pop(key, None)
            raise
        self.require_generation(runner_id, runner_client, generation)
        if (
            not runner_inference_verified(conversation, response)
            and runner_sub_agent_unresolved(response) is None
        ):
            response = httpx.Response(
                409,
                json={"error": "The runner did not accept this session's inference configuration"},
                request=httpx.Request("POST", "/v1/sessions"),
            )
        if response.status_code >= 400 and self._tasks.get(key) is task:
            self._tasks.pop(key, None)
        return response

    async def shutdown(self) -> None:
        """Cancel init requests and join the actual notice writes before their stores close."""
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        if self._notice_writes:
            _, pending = await asyncio.wait(
                self._notice_writes, timeout=_INSTRUCTIONS_NOTICE_TIMEOUT_S
            )
            if pending:
                _logger.warning("Timed out joining instructions notice writes")

    def invalidate_session(
        self, session_id: str, *, runner_id: str | None = None
    ) -> list[asyncio.Task[httpx.Response]]:
        """Retire session readiness, optionally only for its former runner binding."""
        cancelled = []
        for key in list(self._tasks.keys() | self._recovery_ids.keys()):
            if key[2] == session_id and (runner_id is None or key[0] == runner_id):
                task = self._tasks.pop(key, None)
                if task is not None and not task.done():
                    task.cancel()
                    cancelled.append(task)
                self._recovery_ids.pop(key, None)
        return cancelled

    async def _post_initialize(
        self,
        runner_client: httpx.AsyncClient,
        *,
        session_id: str,
        runner_id: str,
        payload: dict[str, object],
        timeout: float,
        resume_interrupted_turn: bool,
        suppress_recovery_turn: bool,
        recovery_id: str | None,
        generation: int,
        trigger: str,
        init_attempt_id: str,
    ) -> httpx.Response:
        with runner_log_scope(session_id, runner_id):
            started_at = time.monotonic()
            diagnostics = {
                **self._diagnostic_context,
                "runner_generation": generation,
                "init_trigger": trigger,
                "init_attempt_id": init_attempt_id,
            }
            # resume/suppress flags describe recovery behavior; init_trigger names the caller.
            _logger.info(
                "Initializing runner session",
                extra=debug_event(
                    "runner_session_init_started",
                    stage="session_init",
                    resume_interrupted_turn=resume_interrupted_turn,
                    suppress_recovery_turn=suppress_recovery_turn,
                    recovery_id=recovery_id,
                    **diagnostics,
                ),
            )
            try:
                response = await runner_client.post(
                    "/v1/sessions",
                    json=payload,
                    timeout=timeout,
                    extensions={"runner_tunnel_generation": generation},
                )
            except (httpx.TransportError, ConnectionError) as exc:
                # Tunnel dropped mid-request; both callers recover on the next
                # runner reconnect, so log without a traceback. The request
                # rides the runner's tunnel: this is the runner going away.
                _logger.warning(
                    "Runner session initialization lost tunnel (%s: %s)",
                    type(exc).__name__,
                    exc,
                    extra=debug_event(
                        "runner_session_init_failed",
                        stage="session_init",
                        exc_type=type(exc).__name__,
                        error_category=ErrorCategory.RUNNER.value,
                        error_impact=ErrorImpact.TRANSIENT.value,
                        duration_ms=round((time.monotonic() - started_at) * 1000),
                        **diagnostics,
                    ),
                )
                raise
            except Exception:
                _logger.exception(
                    "Runner session initialization failed",
                    extra=debug_event(
                        "runner_session_init_failed",
                        stage="session_init",
                        duration_ms=round((time.monotonic() - started_at) * 1000),
                        **diagnostics,
                    ),
                )
                raise
            if 200 <= response.status_code < 300:
                _logger.info(
                    "Runner session initialization finished",
                    extra=debug_event(
                        "runner_session_initialized",
                        stage="session_init",
                        status_code=response.status_code,
                        duration_ms=round((time.monotonic() - started_at) * 1000),
                        **diagnostics,
                    ),
                )
            else:
                body = runner_response_error_body(response)
                log = (
                    _logger.warning
                    if response.status_code in TRANSIENT_REJECTION_STATUSES
                    else _logger.error
                )
                log(
                    "Runner session initialization rejected with HTTP %d: %s",
                    response.status_code,
                    body,
                    # Keeps the failed event name: launch-success KPIs count it.
                    extra=debug_event(
                        "runner_session_init_failed",
                        stage="session_init",
                        failure_kind="rejected",
                        status_code=response.status_code,
                        response_body=body,
                        duration_ms=round((time.monotonic() - started_at) * 1000),
                        **diagnostics,
                    ),
                )
            return response

    def invalidate_runner(
        self, runner_id: str, *, generation: int | None = None
    ) -> list[asyncio.Task[httpx.Response]]:
        """Forget readiness and cancel work belonging to a retired connection."""
        for key in list(self._recovery_ids):
            if key[0] == runner_id and (generation is None or key[1] == generation):
                self._recovery_ids.pop(key)
        stale = [
            key
            for key in self._tasks
            if key[0] == runner_id and (generation is None or key[1] == generation)
        ]
        cancelled = []
        for key in stale:
            task = self._tasks.pop(key)
            if not task.done():
                task.cancel()
                cancelled.append(task)
        return cancelled
