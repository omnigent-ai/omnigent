"""In-process implementations of requests between the planes."""

import asyncio
import logging
import secrets
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx
from fastapi import Request
from pydantic import ValidationError

from omnigent.db.account_authority import (
    account_authority_scope,
    current_account_user,
    target_account_scope,
)
from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identities import router_identity
from omnigent.factory.project_settings import factory_settings
from omnigent.planes.api import (
    RoleSessionReply,
    RoleSessionRequest,
    RoleSessionRestartReply,
    RoleSessionRestartRequest,
    SessionEventsRequest,
    TurnDeliveryRequest,
)
from omnigent.planes.http_client import _record_kept_role_session
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.schemas import ProjectSessionCreateRequest
from omnigent.server.startup_inputs import ManagedStartupInputs, deliver_turn
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import (
    FACTORY_STARTED_BY_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    PROJECT_IDENTITY_RESTART_LABEL_KEY,
    project_identity_restart_claim_is_active,
)
from omnigent.util.session_lifecycle import is_session_closed

_logger = logging.getLogger(__name__)

_ROLE_CREATE_FIELDS = frozenset(
    {
        "agent_id",
        "workspace",
        "git",
        "host_id",
        "model_override",
        "reasoning_effort",
        "harness_override",
        "permission_mode",
        "terminal_launch_args",
        "cost_control_mode_override",
        "subagent_routing_override",
        "mcp_registry_services",
    }
)

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime


def _dropped_note(count: int) -> str:
    if count == 1:
        return "A queued Slack request wasn't sent: its Slack link was removed."
    return f"{count} queued Slack requests weren't sent: their Slack link was removed."


async def withdraw_link_forwards(
    inputs: ManagedStartupInputs, session_id: str, project_id: str, binding_id: str
) -> int | None:
    """Drop *session_id*'s unclaimed forwards through a removed link; ``None`` when the
    session isn't in *project_id* in the current workspace.

    Only a validated forward is saved with a cap, which clients can't set, so an input
    is dropped only when it has one and its text begins as a forward through this link.
    """
    from omnigent.entities import ConversationItem, MessageData
    from omnigent.factory.session_messaging import came_through_link

    conv = await asyncio.to_thread(
        inputs.conversations.get_conversation, session_id, label_keys=()
    )
    if conv is None or conv.project_id != project_id:
        return None

    def forwarded(item: ConversationItem) -> bool:
        data = item.data
        if (
            not isinstance(data, MessageData)
            or data.startup_options is None
            or data.startup_options.factory_level_cap is None
            or not data.content
        ):
            return False
        text = data.content[0].get("text")
        return isinstance(text, str) and came_through_link(text, project_id, binding_id)

    return await inputs.drop_unclaimed(
        session_id, forwarded, note_id=f"slack_unlinked_{binding_id}", note=_dropped_note
    )


class InProcessTurnDelivery:
    """Resolve and deliver a turn on the session side of the interface."""

    def __init__(self, app: Any, inputs: ManagedStartupInputs | None) -> None:
        self._app = app
        self._inputs = inputs

    async def deliver(self, session_id: str, request: TurnDeliveryRequest) -> bool | None:
        if self._inputs is None or request.workspace_id != current_workspace_id():
            return False
        conv = await asyncio.to_thread(
            self._inputs.conversations.get_conversation, session_id, label_keys=request.label_keys
        )
        if conv is None or conv.project_id != request.project_id:
            return False
        return await deliver_turn(
            self._app,
            self._inputs,
            conv,
            request.text,
            user_id=request.user_id,
            stable_id=request.stable_id,
            automatic=request.automatic,
            label_keys=request.label_keys,
            delivery_claim=request.delivery_claim,
        )

    async def withdraw_forwards(
        self, session_id: str, workspace_id: int, project_id: str, binding_id: str
    ) -> int:
        if self._inputs is None or workspace_id != current_workspace_id():
            return 0
        dropped = await withdraw_link_forwards(self._inputs, session_id, project_id, binding_id)
        return dropped or 0


class InProcessSessionEvents:
    """Apply a batch through the same callbacks as the local session hooks.

    All mode continues to call those hooks directly, without a queue or conversion.
    This receiver is also shared by the later internal HTTP handler.
    """

    def __init__(self, runtime: "FactoryRuntime") -> None:
        self._runtime = runtime

    def ready(self) -> bool:
        return True

    async def probe(self, project_id: str) -> None:
        pass

    async def send(self, project_id: str, request: "SessionEventsRequest") -> None:
        with workspace_scope(request.workspace_id):
            if await asyncio.to_thread(self._runtime.session_events_open, project_id):
                await asyncio.to_thread(self._send, project_id, request)

    def _send(self, project_id: str, request: "SessionEventsRequest") -> None:
        from datetime import date

        from omnigent.db.account_authority import account_authority_scope
        from omnigent.entities import Conversation
        from omnigent.factory.runtime import SessionCostDelta, SessionTurnEnd

        with workspace_scope(request.workspace_id):
            for event in request.events:
                with account_authority_scope(
                    event.owner_id,
                    event.owner_generation,
                ):
                    conversation = Conversation(
                        id=event.session_id,
                        root_conversation_id=(
                            event.root_session_id if event.kind == "cost" else event.session_id
                        ),
                        project_id=project_id,
                        created_at=(
                            event.session_created_at
                            if event.session_created_at is not None
                            else event.at
                        )
                        if event.kind == "turn_ended"
                        else 0,
                        updated_at=event.at if event.kind == "turn_ended" else 0,
                        next_position=event.boundary if event.kind == "turn_ended" else None,
                    )
                    if event.kind == "turn_ended":
                        self._runtime._run_hooks(
                            self._runtime._turn_callbacks,
                            SessionTurnEnd(conversation, event.owner_id, event.status),
                        )
                    else:
                        self._runtime._run_hooks(
                            self._runtime._cost_callbacks,
                            SessionCostDelta(
                                conversation,
                                event.owner_id,
                                event.micro_usd / 1_000_000,
                                day=(event.day - date(1970, 1, 1)).days,
                                micro_usd=event.micro_usd,
                            ),
                        )


_ROLE_START_TTL = 600.0
_ROLE_START_LIMIT = 1024


@dataclass
class _RoleStart:
    request: RoleSessionRequest
    task: asyncio.Task[RoleSessionReply] = field(init=False)
    completed_at: float | None = None
    shared: bool = False


async def ensure_role_session_runner(
    request: Request,
    session: Conversation,
    conversation_store: ConversationStore,
    role_name: str,
) -> None:
    """Restore a local role runner through ordinary on-demand session recovery."""
    from omnigent.server.routes._sessions.orchestration import _managed_host_connected_elsewhere
    from omnigent.server.routes.sessions import (
        _get_runner_client,
        ensure_runner_connected,
    )

    runner_router = request.app.state.runner_router
    runner_client = await _get_runner_client(session.id, runner_router, conversation=session)
    if runner_client is not None:
        return
    if request.app.state.host_registry.get(session.host_id) is None:
        host_store = request.app.state.host_store
        host = (
            await asyncio.to_thread(host_store.get_host, session.host_id)
            if host_store is not None
            else None
        )
        if host is not None and host.sandbox_provider is not None:
            if await _managed_host_connected_elsewhere(session, host, request.app.state):
                return
        else:
            if runner_router is not None and await asyncio.to_thread(
                runner_router.host_is_on_another_replica, session.host_id
            ):
                return
            raise OmnigentError(
                f"Connect a host to start the {role_name}",
                code=ErrorCode.FACTORY_ROLE_AGENT_REQUIRED,
            )
    try:
        runner_client, session = await ensure_runner_connected(
            session_id=session.id,
            conv=session,
            app_state=request.app.state,
            conversation_store=conversation_store,
            runner_router=runner_router,
            raise_host_refusal=True,
            request=request,
        )
    except OmnigentError as exc:
        if exc.code == ErrorCode.WRONG_REPLICA:
            return
        raise
    if runner_client is None:
        if runner_router is not None and await asyncio.to_thread(
            runner_router.host_is_on_another_replica, session.host_id
        ):
            return
        raise OmnigentError(
            "The role session's runner is unavailable; retry the request",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )


class InProcessRoleSessions:
    """Join starts within this process while the session store allocates its own id."""

    def __init__(self, app: Any, conversations: ConversationStore) -> None:
        self._app = app
        self._conversations = conversations
        self._starts: dict[tuple[Any, ...], _RoleStart] = {}
        self._starts_lock = threading.Lock()
        self._closed = False

    async def aclose(self) -> None:
        """Cancel and join creates owned by this receiver before the app shuts down."""
        with self._starts_lock:
            self._closed = True
            tasks = [entry.task for entry in self._starts.values() if not entry.task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with self._starts_lock:
            self._starts.clear()

    async def create(self, request: RoleSessionRequest) -> RoleSessionReply:
        with ExitStack() as stack:
            if request.starter_authority is not None:
                stack.enter_context(
                    target_account_scope(
                        request.starter_authority.user_id, request.starter_authority.generation
                    )
                )
            if request.authority is not None:
                stack.enter_context(
                    account_authority_scope(
                        request.authority.user_id, request.authority.generation
                    )
                )
            return await self._join(request)

    async def restart(self, request: RoleSessionRestartRequest) -> RoleSessionRestartReply:
        with ExitStack() as stack:
            if request.starter_authority is not None:
                stack.enter_context(
                    target_account_scope(
                        request.starter_authority.user_id,
                        request.starter_authority.generation,
                    )
                )
            if request.authority is not None:
                stack.enter_context(
                    account_authority_scope(
                        request.authority.user_id, request.authority.generation
                    )
                )
            return await self._restart(request)

    async def discard(self, session_id: str) -> None:
        """Archive a private candidate, retaining and counting it if archival fails."""
        try:
            await self._discard(session_id)
        except Exception:
            _record_kept_role_session()
            _logger.warning("Failed to archive losing role session %s", session_id, exc_info=True)

    async def _restart(self, request: RoleSessionRestartRequest) -> RoleSessionRestartReply:
        if request.workspace_id != current_workspace_id():
            raise OmnigentError("Role session not found", code=ErrorCode.NOT_FOUND)
        if not self._app.state.factory_enabled_for(request.user_id):
            raise OmnigentError(
                "Role session restart is unavailable", code=ErrorCode.RUNNER_UNAVAILABLE
            )
        factory = self._app.state.factory
        projects = factory._project_store if factory is not None else None

        def require_current_roles() -> None:
            if factory is None or projects is None:
                raise OmnigentError(
                    "Role session restart is unavailable", code=ErrorCode.RUNNER_UNAVAILABLE
                )
            project = projects.get(request.project_id, user_id=request.user_id)
            if project is None or factory_settings(project.config).get("enabled") is not True:
                raise OmnigentError(
                    "Role session restart is unavailable", code=ErrorCode.RUNNER_UNAVAILABLE
                )
            router_id = router_identity(factory, project)
            router = (
                factory.identities.get_identity(project.id, router_id)
                if router_id is not None
                else None
            )
            source = (
                factory.live_identity_session(project, router, read_only=True)
                if router is not None
                else None
            )
            target = factory.identities.get_identity(project.id, request.identity_id)
            if (
                router is None
                or source is None
                or source.id != request.source_session_id
                or target is None
            ):
                raise OmnigentError("The role session changed; retry", code=ErrorCode.CONFLICT)
            if target.id == router.id:
                raise OmnigentError("The Lead cannot restart itself", code=ErrorCode.FORBIDDEN)
            factory.check_identity_start(
                project,
                target,
                source_session_id=request.source_session_id,
                from_agent=True,
            )
            active = factory.live_identity_session(project, target, read_only=True)
            if active is None or active.id != request.session_id:
                raise OmnigentError("The role session changed; retry", code=ErrorCode.CONFLICT)

        async def current(*, runner_may_change: bool = False) -> Conversation:
            session = await asyncio.to_thread(
                self._conversations.get_conversation, request.session_id
            )
            if (
                session is None
                or session.archived
                or is_session_closed(session.labels, session.title)
                or session.project_id != request.project_id
                or session.labels.get(PROJECT_IDENTITY_LABEL_KEY) != request.identity_id
                or PROJECT_IDENTITY_PENDING_LABEL_KEY in session.labels
                or session.host_id != request.host_id
                or (not runner_may_change and session.runner_id != request.runner_id)
            ):
                raise OmnigentError("The role session changed; retry", code=ErrorCode.CONFLICT)
            if self._app.state.permission_store is not None:
                if request.user_id is None:
                    raise OmnigentError("Role session not found", code=ErrorCode.NOT_FOUND)
                grant, deleted = await asyncio.gather(
                    asyncio.to_thread(
                        self._app.state.permission_store.get,
                        request.user_id,
                        session.root_conversation_id,
                    ),
                    asyncio.to_thread(
                        self._app.state.permission_store.deleted_accounts,
                        [request.user_id],
                    ),
                )
                if request.user_id in deleted or grant is None or grant.level < LEVEL_OWNER:
                    raise OmnigentError("Role session not found", code=ErrorCode.NOT_FOUND)
            await asyncio.to_thread(require_current_roles)
            return session

        session = await current()
        from omnigent.runtime import pending_elicitations

        def refuse_pending(candidate: Conversation) -> None:
            if max(
                candidate.pending_elicitation_count or 0,
                pending_elicitations.count_for(candidate.id),
            ) or session_routes._blocked_on_for(candidate.id, candidate.blocked_on):
                raise OmnigentError(
                    "The teammate is waiting for a person's approval or input",
                    code=ErrorCode.CONFLICT,
                )

        from omnigent.server.routes import sessions as session_routes
        from omnigent.server.routes.sessions.routes_events import (
            _raise_if_runner_on_another_replica,
        )

        refuse_pending(session)
        previous_claim = session.labels.get(PROJECT_IDENTITY_RESTART_LABEL_KEY)
        if project_identity_restart_claim_is_active(previous_claim):
            raise OmnigentError("The role session is restarting; retry", code=ErrorCode.CONFLICT)
        claim = f"{int(time.time())}:{secrets.token_hex(16)}"
        claimed = await asyncio.to_thread(
            self._conversations.replace_label_if,
            session.id,
            PROJECT_IDENTITY_RESTART_LABEL_KEY,
            expected=previous_claim,
            value=claim,
        )
        if not claimed:
            raise OmnigentError("The role session is restarting; retry", code=ErrorCode.CONFLICT)

        async def restart() -> RoleSessionRestartReply:
            nonlocal release_claim
            from omnigent.runner.transports.ws_tunnel.transport import CANCEL_ON_ABANDON
            from omnigent.server.routes._sessions.orchestration import (
                _cancel_runner_relays,
                _NativeTerminalCheck,
            )

            def refuse_intentional_stop(candidate: Conversation) -> None:
                marker = session_routes._intentional_stop_sessions.get(candidate.id)
                if marker is not None and marker in (request.runner_id, candidate.runner_id):
                    raise OmnigentError(
                        "The teammate is being stopped by a person", code=ErrorCode.CONFLICT
                    )

            async def guard_recovery(_candidate: Conversation) -> None:
                candidate = await current(runner_may_change=True)
                refuse_pending(candidate)
                refuse_intentional_stop(candidate)

            initializer = getattr(self._app.state, "runner_session_initializer", None)

            async def settle_recovered_stop(candidate: Conversation) -> None:
                previous_marker = session_routes._intentional_stop_sessions.get(candidate.id)
                recoverer = getattr(self._app.state, "host_session_recoverer", None)
                if recoverer is not None:
                    try:
                        await asyncio.to_thread(recoverer.stop_recovery, candidate)
                    except Exception:
                        _logger.warning(
                            "Failed to stop recovery for replacement runner %s",
                            candidate.runner_id,
                            exc_info=True,
                        )
                try:
                    if candidate.host_id is not None and candidate.runner_id is not None:
                        session_routes._intentional_stop_sessions[candidate.id] = (
                            candidate.runner_id
                        )
                        await session_routes._stop_session_host_runner(
                            candidate.id,
                            candidate.host_id,
                            candidate.runner_id,
                            getattr(self._app.state, "host_registry", None),
                            expect_already_stopped=True,
                        )
                except Exception:
                    _logger.warning(
                        "Failed to stop replacement runner %s",
                        candidate.runner_id,
                        exc_info=True,
                    )

                def restore_binding() -> None:
                    current = self._conversations.get_conversation(candidate.id)
                    if current is None or current.runner_id != candidate.runner_id:
                        return
                    if (
                        self._conversations.clear_runner_id(candidate.id, expected_runner=current)
                        and request.runner_id is not None
                    ):
                        self._conversations.set_runner_id(candidate.id, request.runner_id)

                try:
                    await asyncio.to_thread(restore_binding)
                except Exception:
                    _logger.warning(
                        "Failed to restore the runner binding for session %s",
                        candidate.id,
                        exc_info=True,
                    )
                if previous_marker is None:
                    if (
                        session_routes._intentional_stop_sessions.get(candidate.id)
                        == candidate.runner_id
                    ):
                        session_routes._intentional_stop_sessions.pop(candidate.id, None)
                else:
                    session_routes._intentional_stop_sessions[candidate.id] = previous_marker
                try:
                    registry = getattr(self._app.state, "tunnel_registry", None)
                    if registry is not None and candidate.runner_id is not None:
                        connection = registry.get(candidate.runner_id)
                        if connection is not None:
                            registry.deregister(candidate.runner_id, connection, retire=False)
                except Exception:
                    _logger.warning(
                        "Failed to retire replacement runner tunnel %s",
                        candidate.runner_id,
                        exc_info=True,
                    )
                retired: list[asyncio.Task[Any]] = []
                if initializer is not None:
                    try:
                        retired.extend(
                            initializer.invalidate_session(
                                candidate.id, runner_id=candidate.runner_id
                            )
                        )
                    except Exception:
                        _logger.warning(
                            "Failed to invalidate replacement initialization for session %s",
                            candidate.id,
                            exc_info=True,
                        )
                try:
                    retired.extend(_cancel_runner_relays([candidate.id]))
                except Exception:
                    _logger.warning(
                        "Failed to cancel replacement relay for session %s",
                        candidate.id,
                        exc_info=True,
                    )
                if retired:
                    await asyncio.gather(*retired, return_exceptions=True)

            async def settle_rebound_after_error() -> None:
                try:
                    candidate = await asyncio.to_thread(
                        self._conversations.get_conversation, request.session_id
                    )
                except Exception:
                    _logger.warning(
                        "Failed to resolve a replacement runner for session %s",
                        request.session_id,
                        exc_info=True,
                    )
                    return
                if (
                    candidate is not None
                    and candidate.project_id == request.project_id
                    and candidate.host_id == request.host_id
                    and candidate.runner_id is not None
                    and candidate.runner_id != request.runner_id
                    and candidate.labels.get(PROJECT_IDENTITY_RESTART_LABEL_KEY) == claim
                ):
                    await settle_recovered_stop(candidate)

            abandon = {CANCEL_ON_ABANDON: True}
            fresh = await current()
            refuse_pending(fresh)
            runner_router = self._app.state.runner_router
            refuse_intentional_stop(fresh)
            runner_client = await session_routes._get_runner_client(
                fresh.id, runner_router, conversation=fresh, for_control=True
            )
            recovered = runner_client is None
            if runner_client is None:
                await _raise_if_runner_on_another_replica(
                    fresh, self._app.state, self._conversations
                )
                # Recovery can launch a replacement behind cancellation shielding.
                # Retain the claim until that replacement is fully ready or the
                # stale claim expires, so another restart cannot overlap it.
                release_claim = False
                try:
                    runner_client, fresh = await session_routes.ensure_runner_connected(
                        session_id=fresh.id,
                        conv=fresh,
                        app_state=self._app.state,
                        conversation_store=self._conversations,
                        runner_router=runner_router,
                        raise_host_refusal=True,
                        recovery_guard=guard_recovery,
                    )
                except asyncio.CancelledError:
                    await asyncio.shield(settle_rebound_after_error())
                    raise
                except Exception:
                    await asyncio.shield(settle_rebound_after_error())
                    raise
                if runner_client is None:
                    raise OmnigentError(
                        "The role session's runner is unavailable; retry the request",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                fresh = await current(runner_may_change=True)
                refuse_pending(fresh)
                try:
                    refuse_intentional_stop(fresh)
                except OmnigentError:
                    # Stop intent for the old runner wins after a replacement binds.
                    # End that runner and its connect-hook lifecycle too.
                    await asyncio.shield(settle_recovered_stop(fresh))
                    raise
            else:
                fresh = await current()
                refuse_pending(fresh)
                refuse_intentional_stop(fresh)
                release_claim = False
                delivered = await session_routes._stop_session_via_runner(
                    fresh.id, runner_router, abandon
                )
                release_claim = True
                fresh = await current()
                refuse_pending(fresh)
                refuse_intentional_stop(fresh)
                if not delivered:
                    raise OmnigentError(
                        "The role session stopped before its restart was confirmed; retry",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
            try:
                response = await asyncio.wait_for(
                    runner_client.delete(
                        f"/v1/sessions/{fresh.id}",
                        timeout=30.0,
                        extensions=abandon,
                    ),
                    timeout=30.0,
                )
            except (TimeoutError, httpx.HTTPError, ConnectionError) as exc:
                release_claim = False
                raise OmnigentError(
                    "The role session restart outcome is unknown; retry in a few minutes",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                ) from exc
            except asyncio.CancelledError:
                release_claim = False
                raise
            finally:
                if initializer is not None:
                    retired = initializer.invalidate_session(fresh.id)
                    if retired:
                        await asyncio.gather(*retired, return_exceptions=True)
            if response.status_code not in (200, 204, 404):
                raise OmnigentError(
                    "The role session could not be stopped for restart",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            release_claim = False
            fresh = await current(runner_may_change=recovered)
            labels = await asyncio.to_thread(
                self._conversations.get_labels, fresh.id, (PROJECT_IDENTITY_RESTART_LABEL_KEY,)
            )
            if labels.get(PROJECT_IDENTITY_RESTART_LABEL_KEY) != claim:
                raise OmnigentError("The role restart changed; retry", code=ErrorCode.CONFLICT)
            retired_relays = _cancel_runner_relays([fresh.id])
            if retired_relays:
                await asyncio.gather(*retired_relays, return_exceptions=True)
            terminal_ready = await session_routes._ensure_runner_session_initialized(
                fresh.id,
                fresh,
                runner_client,
                self._conversations,
                initializer=initializer,
                suppress_recovery_turn=True,
                require_success=True,
                trigger="factory_explicit_restart",
            )
            if not terminal_ready and await _NativeTerminalCheck()(fresh):
                outcome = await session_routes._ensure_native_terminal_ready(
                    runner_client,
                    fresh.id,
                    fresh,
                    persist_resource_event=False,
                    runner_router=runner_router,
                )
                if outcome.error is not None:
                    raise OmnigentError(outcome.error.message, code=ErrorCode.RUNNER_UNAVAILABLE)
            await session_routes._ensure_runner_relay_ready(
                fresh.id,
                fresh.runner_id,
                runner_client,
                self._conversations,
                conversation=fresh,
            )
            await current(runner_may_change=recovered)
            if request.started_by is not None:
                await asyncio.to_thread(
                    self._conversations.set_labels,
                    fresh.id,
                    {FACTORY_STARTED_BY_LABEL_KEY: request.started_by},
                )
            release_claim = True
            return RoleSessionRestartReply(session_id=fresh.id, recovered=recovered)

        release_claim = True
        try:
            async with asyncio.timeout(60):
                return await restart()
        except TimeoutError as exc:
            raise OmnigentError(
                "The role session restart did not become ready; retry the request",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            ) from exc
        finally:
            if release_claim:
                await asyncio.shield(
                    asyncio.to_thread(
                        self._conversations.replace_label_if,
                        session.id,
                        PROJECT_IDENTITY_RESTART_LABEL_KEY,
                        expected=claim,
                        value=None,
                    )
                )

    async def _discard(self, session_id: str) -> None:
        with self._starts_lock:
            found = next(
                (
                    (key, entry)
                    for key, entry in self._starts.items()
                    if entry.request.workspace_id == current_workspace_id()
                    and entry.task.done()
                    and not entry.task.cancelled()
                    and entry.task.exception() is None
                    and entry.task.result().session_id == session_id
                ),
                None,
            )
            if found is not None:
                key, entry = found
                if not entry.shared:
                    # Stop borrowers before releasing the lock to read or archive the session.
                    del self._starts[key]
        if found is None:
            _record_kept_role_session()
            _logger.info("Keeping role session %s because its start entry is gone", session_id)
            return
        if found[1].shared:
            _record_kept_role_session()
            _logger.debug("Keeping shared role session %s", session_id)
            return
        request = found[1].request
        session = await asyncio.to_thread(self._conversations.get_conversation, session_id)
        if (
            session is None
            or session.project_id != request.project_id
            or session.labels.get(PROJECT_IDENTITY_LABEL_KEY) != request.identity_id
        ):
            return
        if self._app.state.permission_store is not None:
            owner = await asyncio.to_thread(
                self._conversations.get_session_owner, session_id, owner_only=True
            )
            if owner != request.user_id:
                return
        context = Request({"type": "http", "app": self._app, "headers": []})
        await self._app.state.session_archive(context, request.user_id, session_id)

    async def _join(self, request: RoleSessionRequest) -> RoleSessionReply:
        if request.workspace_id != current_workspace_id():
            raise OmnigentError("Role session not found", code=ErrorCode.NOT_FOUND)
        if not self._app.state.factory_enabled_for(request.user_id):
            raise OmnigentError(
                "Role session creation is unavailable", code=ErrorCode.RUNNER_UNAVAILABLE
            )
        factory = self._app.state.factory
        projects = factory._project_store if factory is not None else None
        project = (
            await asyncio.to_thread(projects.get, request.project_id, user_id=request.user_id)
            if projects is not None
            else None
        )
        if project is None or factory_settings(project.config).get("enabled") is not True:
            raise OmnigentError(
                "Role session creation is unavailable", code=ErrorCode.RUNNER_UNAVAILABLE
            )
        authority = request.authority
        key = (
            request.workspace_id,
            request.project_id,
            request.identity_id,
            request.user_id,
            authority.user_id if authority else None,
            authority.generation if authority else None,
            request.start_key,
        )
        while True:
            with self._starts_lock:
                if self._closed:
                    raise OmnigentError(
                        "Role starts are shutting down", code=ErrorCode.RUNNER_UNAVAILABLE
                    )
                now = time.monotonic()
                for expired in [
                    k
                    for k, entry in self._starts.items()
                    if entry.completed_at is not None
                    and now - entry.completed_at >= _ROLE_START_TTL
                ]:
                    del self._starts[expired]
                entry = self._starts.get(key)
                joined = entry is not None
                if entry is None:
                    if len(self._starts) >= _ROLE_START_LIMIT:
                        finished = [
                            (value.completed_at, k)
                            for k, value in self._starts.items()
                            if value.completed_at is not None
                        ]
                        completed = (
                            min(finished, key=lambda item: item[0])[1] if finished else None
                        )
                        if completed is not None:
                            del self._starts[completed]
                        else:
                            raise OmnigentError(
                                "Role starts are busy; retry the request",
                                code=ErrorCode.RUNNER_UNAVAILABLE,
                            )
                    entry = _RoleStart(request)
                    entry.task = asyncio.create_task(self._create(request))
                    self._starts[key] = entry
                    entry.task.add_done_callback(
                        lambda done, slot=entry: self._finished(key, slot, done)
                    )
                else:
                    entry.shared = True
            if (
                joined
                and entry.task.done()
                and not entry.task.cancelled()
                and entry.task.exception() is None
            ):
                previous = entry.task.result()
                existing = await asyncio.to_thread(
                    self._conversations.get_conversation, previous.session_id
                )
                reusable = (
                    existing is not None
                    and not existing.archived
                    and not is_session_closed(existing.labels, existing.title)
                    and existing.project_id == request.project_id
                    and existing.labels.get(PROJECT_IDENTITY_LABEL_KEY) == request.identity_id
                )
                if reusable and self._app.state.permission_store is not None:
                    owner = await asyncio.to_thread(
                        self._conversations.get_session_owner, previous.session_id, owner_only=True
                    )
                    reusable = owner == request.user_id
                if not reusable:
                    with self._starts_lock:
                        if self._starts.get(key) is entry:
                            del self._starts[key]
                    continue
            result = await asyncio.shield(entry.task)
            if current_account_user() is not None:
                permissions = self._app.state.permission_store
                if permissions is None:
                    raise OmnigentError(
                        "Account authority is unavailable", code=ErrorCode.UNAUTHORIZED
                    )
                try:
                    await asyncio.to_thread(
                        permissions.validate_account_authority, request.user_id
                    )
                except Exception:
                    # Revoked creates must not leave live candidates without a role binding.
                    if not entry.shared:
                        await self.discard(result.session_id)
                    raise
            return result.model_copy(update={"joined": joined})

    def _finished(
        self, key: tuple[Any, ...], entry: _RoleStart, task: asyncio.Task[RoleSessionReply]
    ) -> None:
        failed = task.cancelled() or task.exception() is not None
        with self._starts_lock:
            if self._starts.get(key) is entry:
                if failed:
                    del self._starts[key]
                else:
                    entry.completed_at = time.monotonic()

    async def _create(self, request: RoleSessionRequest) -> RoleSessionReply:
        if not request.fields.get("agent_id"):
            raise OmnigentError(
                "agent_id is required to start this role", code=ErrorCode.INVALID_INPUT
            )
        try:
            body = ProjectSessionCreateRequest.model_validate(
                {
                    **{
                        key: value
                        for key, value in request.fields.items()
                        if key in _ROLE_CREATE_FIELDS
                    },
                    "project_id": request.project_id,
                    "title": request.title,
                }
            )
        except ValidationError as exc:
            raise OmnigentError(
                "Invalid role session settings", code=ErrorCode.INVALID_INPUT
            ) from exc

        headers = []
        if request.client_surface is not None:
            headers.append((b"x-omnigent-client", request.client_surface.encode("ascii")))
        if request.browser_agent_tools is not None:
            headers.append(
                (b"x-omnigent-browser-agent-tools", request.browser_agent_tools.encode("ascii"))
            )
        context = Request({"type": "http", "app": self._app, "headers": headers})
        session = await self._app.state.session_create(
            context,
            request.user_id,
            body,
            identity_source=request.identity_source,
            role_session=request,
        )
        return RoleSessionReply(session_id=session.id, joined=False)
