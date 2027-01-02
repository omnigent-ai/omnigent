"""In-process implementations of requests between the planes."""

import asyncio
import logging
import threading
import time
from collections.abc import Coroutine
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from fastapi import Request
from pydantic import Field, ValidationError
from starlette.datastructures import Headers

from omnigent.db.account_authority import (
    account_authority_scope,
    current_account_user,
    target_account_scope,
)
from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.entities import Conversation, Project
from omnigent.entities.conversation import MessageData
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.project_settings import factory_enabled
from omnigent.factory.session_control import session_in_project
from omnigent.factory.session_overlay import identity_launch_label_updates
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.planes.api import (
    CommentReceipt,
    IntakeReceipt,
    RoleSessionReply,
    RoleSessionRequest,
    SessionEventsRequest,
    SessionInterruptReply,
    SessionInterruptRequest,
    SessionPromptAnswerReply,
    SessionPromptAnswerRequest,
    TicketCommentRequest,
    TicketCreateRequest,
    TicketIntakeRequest,
    TicketReceipt,
    TicketUpdateReceipt,
    TicketUpdateRequest,
    TicketWriteError,
    TicketWriteErrorCode,
    TicketWriteRequest,
    TurnDeliveryRequest,
)
from omnigent.planes.http_client import _record_kept_role_session
from omnigent.runner.routing import ROUTING_LABEL_KEYS
from omnigent.server.mcp_identity import session_turn_user
from omnigent.server.routes._sessions.common import _INTERRUPT_LABEL_KEYS, _TURN_ACTOR_LABEL
from omnigent.server.schemas import ProjectSessionCreateRequest
from omnigent.server.startup_inputs import (
    InterruptContext,
    ManagedStartupInputs,
    deliver_turn,
    factory_input_saved,
)
from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL, TURN_LEVEL_CAP_LABEL
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
)
from omnigent.stores.factory_delivery import FactoryDeliveryCollision
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, is_session_closed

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
        "host_type",
        "sandbox_provider",
        "sandbox_profile_id",
        "workspaces",
    }
)

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime


class InProcessTicketWrites:
    """Reload caller provenance and dispatch a ticket write once through existing actions."""

    supports_expected_last_position = True

    def __init__(self, runtime: "FactoryRuntime", *, app: Any | None = None) -> None:
        self._runtime = runtime
        self._app = app

    async def create(self, request: TicketCreateRequest) -> TicketReceipt | TicketWriteError:
        return await self._run(request, TicketReceipt)

    async def update(self, request: TicketUpdateRequest) -> TicketUpdateReceipt | TicketWriteError:
        return await self._run(request, TicketUpdateReceipt)

    async def comment(self, request: TicketCommentRequest) -> CommentReceipt | TicketWriteError:
        return await self._run(request, CommentReceipt)

    async def intake(self, request: TicketIntakeRequest) -> IntakeReceipt | TicketWriteError:
        return await self._run(request, IntakeReceipt)

    @staticmethod
    def _unknown() -> TicketWriteError:
        return TicketWriteError(
            code="outcome_unknown",
            message="The write outcome is unknown; check the board before submitting again.",
        )

    async def _run[Receipt: (TicketReceipt, TicketUpdateReceipt, CommentReceipt, IntakeReceipt)](
        self, request: TicketWriteRequest, receipt: type[Receipt]
    ) -> Receipt | TicketWriteError:
        def perform() -> Receipt | TicketWriteError:
            return self._perform(request, receipt)

        try:
            return await to_thread_joined(perform)
        except Exception:
            # Dispatch may have committed even when its reply never reached this task.
            _logger.exception("Ticket write dispatch failed")
            return self._unknown()

    def _source(
        self,
        request: TicketWriteRequest,
        label_keys: tuple[str, ...],
        *,
        source_project: Project | None = None,
    ) -> tuple[Conversation, int | None]:
        from omnigent.factory.access import not_found
        from omnigent.server.factory_turn_cap import effective_level_cap, enabled

        store = self._runtime.conversation_store
        if store is None:
            raise OmnigentError("Session caps are unavailable", code=ErrorCode.FORBIDDEN)
        try:
            source = store.get_conversation(request.actor.session_id, label_keys=label_keys)
        except Exception as exc:
            raise OmnigentError(
                "The session's effective cap cannot be read", code=ErrorCode.FORBIDDEN
            ) from exc
        if source is None or source.archived:
            # Refuse unavailable sessions uniformly so callers cannot probe session IDs.
            raise OmnigentError("The source session is unavailable", code=ErrorCode.FORBIDDEN)
        try:
            owner = self._runtime.owner_of_session(source)
            cap_owner = source_project.user_id if source_project is not None else owner
            cap = effective_level_cap(
                source.labels,
                forwarded=self._app is not None and enabled(self._app, cap_owner),
            )
        except Exception as exc:
            raise OmnigentError(
                "The session's effective cap cannot be read", code=ErrorCode.FORBIDDEN
            ) from exc
        identity_id = source.labels.get(PROJECT_IDENTITY_LABEL_KEY)
        if request.actor.agent_identity_id != identity_id:
            raise OmnigentError("The session identity has changed", code=ErrorCode.FORBIDDEN)
        source_project_id = (
            request.source_project_id
            if isinstance(request, TicketIntakeRequest)
            else request.project_id
        )
        if source.project_id != source_project_id:
            raise not_found()
        return source, cap

    def _perform[Receipt: (TicketReceipt, TicketUpdateReceipt, CommentReceipt, IntakeReceipt)](
        self, request: TicketWriteRequest, receipt: type[Receipt]
    ) -> Receipt | TicketWriteError:
        from omnigent.factory import board_reads, intake, tickets
        from omnigent.factory.access import agent_caller, not_found
        from omnigent.factory.runtime import (
            _ROLE_LINEAGE_MAX,
            _TICKET_WRITE_CHANGES,
            COORDINATION_LABEL_KEYS,
            LIVE_IDENTITY_LABEL_KEYS,
            collect_ticket_writes,
        )
        from omnigent.factory.tools import _ask_receipt, _write_receipt

        if request.workspace_id != current_workspace_id():
            return TicketWriteError(
                code="resource_not_found", message="Project or ticket not found"
            )
        factory = self._runtime
        label_keys = tuple(
            sorted(
                {
                    *COORDINATION_LABEL_KEYS,
                    *LIVE_IDENTITY_LABEL_KEYS,
                    TURN_LEVEL_CAP_LABEL,
                    FORWARDED_INPUT_CAP_LABEL,
                    _TURN_ACTOR_LABEL,
                    SIDE_CHAT_LABEL_KEY,
                }
            )
        )
        with (
            workspace_scope(request.workspace_id),
            factory.bounded_session_reads(label_keys),
            ExitStack() as scope,
        ):
            changes = _TICKET_WRITE_CHANGES.get()
            if changes is None:
                changes = scope.enter_context(collect_ticket_writes())
            previous_changes = len(changes)
            try:
                intake_projects: tuple[Project, Project] | None = None
                if isinstance(request, TicketIntakeRequest):
                    project = board_reads.core_project(factory, request.project_id)
                    source_project = board_reads.core_project(factory, request.source_project_id)
                    intake_projects = (source_project, project)
                else:
                    project = factory.project(request.project_id)
                    if project is None or not factory.project_active(project):
                        raise not_found()
                source, cap = self._source(
                    request,
                    label_keys,
                    source_project=intake_projects[0] if intake_projects is not None else None,
                )
                owner = factory.owner_of_session(source)
                user_id = session_turn_user(source, owner)
                if request.actor.user_id is not None and request.actor.user_id != user_id:
                    from omnigent.server.auth import LEVEL_EDIT
                    from omnigent.server.permissions import (
                        check_session_access,
                        project_session_access_scope,
                    )
                    from omnigent.server.session_orchestration import require_owned_session

                    store = factory.conversation_store
                    permissions = factory.permission_store
                    if store is None or permissions is None:
                        raise OmnigentError(
                            "The session user has changed", code=ErrorCode.FORBIDDEN
                        )
                    if isinstance(request, TicketIntakeRequest) and request.ingress == "route":
                        require_owned_session(
                            source.id,
                            request.actor.user_id,
                            store,
                            permissions,
                            label_keys=label_keys,
                            conversation_cache={source.id: source},
                        )
                    else:
                        try:
                            item = (
                                store.get_item(
                                    source.id, request.opener_item_id, reject_ambiguous=True
                                )
                                if request.opener_item_id
                                else None
                            )
                        except Exception as exc:
                            raise OmnigentError(
                                "The session user has changed", code=ErrorCode.FORBIDDEN
                            ) from exc
                        if (
                            item is None
                            or item.type != "message"
                            or not isinstance(item.data, MessageData)
                            or item.data.role != "user"
                            or not item.created_by
                            or item.created_by != request.actor.user_id
                        ):
                            raise OmnigentError(
                                "The session user has changed", code=ErrorCode.FORBIDDEN
                            )
                        with (
                            factory.bounded_session_reads(
                                label_keys,
                                active_projects=() if intake_projects else (project,),
                            ),
                            project_session_access_scope(factory),
                        ):
                            allowed = check_session_access(
                                request.actor.user_id,
                                source.id,
                                LEVEL_EDIT,
                                permissions,
                                store,
                                conversation=source,
                                label_keys=label_keys,
                                max_ancestors=_ROLE_LINEAGE_MAX,
                            )
                        if not allowed:
                            raise OmnigentError(
                                "The session user has changed", code=ErrorCode.FORBIDDEN
                            )
                    user_id = request.actor.user_id
                values = request.model_dump(
                    exclude={"workspace_id", "project_id", "actor", "opener_item_id"}
                )
                if isinstance(request, TicketIntakeRequest):
                    if cap is not None:
                        raise OmnigentError(
                            "Capped turns cannot file cross-project requests",
                            code=ErrorCode.FORBIDDEN,
                        )
                    values.pop("source_project_id")
                    values.pop("ingress")
                    actor = {"run_as": user_id} if user_id else None
                    result = intake.file_ticket(
                        factory,
                        source,
                        actor,
                        intake.FileTicket(project_id=request.project_id, **values),
                        projects=intake_projects,
                    )
                else:
                    caller = agent_caller(
                        factory,
                        project,
                        source.id,
                        user_id,
                        cap,
                        conversation=source,
                        credential_owner=owner,
                    )
                    if isinstance(request, TicketCreateRequest):
                        result = tickets.create_ticket(factory, caller, **values)
                    else:
                        ticket_id = values.pop("ticket_id")
                        result = (
                            tickets.update_ticket(factory, caller, ticket_id, **values)
                            if isinstance(request, TicketUpdateRequest)
                            else tickets.comment_on_ticket(factory, caller, ticket_id, **values)
                        )
                    written = _write_receipt(result)
                    if isinstance(request, TicketUpdateRequest):
                        written["ask"] = _ask_receipt(result)
                    result = written
                return receipt.model_validate(result)
            except Exception as exc:
                # Enrichment can fail with an ordinary refusal after publication.
                if len(changes) > previous_changes or isinstance(exc, TimeoutError):
                    return self._unknown()
                limit_error = intake.ticket_write_limit_error(exc)
                if limit_error is not None:
                    code, message, retry_after = limit_error
                    return TicketWriteError(code=code, message=message, retry_after=retry_after)
                if isinstance(exc, ValidationError):
                    return TicketWriteError(code="invalid", message="Invalid ticket write")
                if isinstance(exc, OmnigentError):
                    codes: dict[str, TicketWriteErrorCode] = {
                        ErrorCode.NOT_FOUND: "resource_not_found",
                        ErrorCode.FORBIDDEN: "refused",
                        ErrorCode.INVALID_INPUT: "invalid",
                        ErrorCode.CONFLICT: "conflict",
                        ErrorCode.STORAGE_UNAVAILABLE: "storage_unavailable",
                    }
                    code = codes.get(exc.code)
                    if code is not None:
                        return TicketWriteError(
                            code=code,
                            message="Project or ticket not found"
                            if code == "resource_not_found"
                            and not isinstance(request, TicketIntakeRequest)
                            else exc.message,
                        )
                _logger.exception("Ticket write outcome could not be established")
                return self._unknown()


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

    #: A turn's level cap is saved as a forwarded input's, kept until the turn ends.
    keeps_level_cap = True

    def __init__(self, app: Any, inputs: ManagedStartupInputs | None) -> None:
        self._app = app
        self._inputs = inputs

    async def answer_prompt(self, request: SessionPromptAnswerRequest) -> SessionPromptAnswerReply:
        from omnigent.factory.session_prompts import receive_prompt_answer
        from omnigent.server.routes._sessions.helpers import _apply_pending_policy_ask_writes
        from omnigent.server.routes._sessions.orchestration import _resolve_elicitation
        from omnigent.server.session_live_state import settle_pending_count_writes

        async def post_accept(target: Conversation, data: dict[str, Any]) -> None:
            try:
                await settle_pending_count_writes()
            finally:
                # Only a taken verdict applies/drops the stash; an uncertain send leaves it for UI.
                await _apply_pending_policy_ask_writes(
                    target.id,
                    target,
                    self._app.state.factory.conversation_store,
                    self._app.state.agent_store,
                    data,
                )

        return await receive_prompt_answer(
            self._app, request, resolve=_resolve_elicitation, post_accept=post_accept
        )

    async def interrupt(self, request: SessionInterruptRequest) -> SessionInterruptReply:
        from omnigent.server.feature_flags import factory_may_be_enabled

        handler = getattr(self._app.state, "session_interrupt", None)
        if (
            not factory_may_be_enabled(self._app.state.feature_flags)
            or self._inputs is None
            or handler is None
        ):
            raise OmnigentError("Interrupt is unavailable", code=ErrorCode.RUNNER_UNAVAILABLE)
        if request.workspace_id != current_workspace_id():
            raise OmnigentError("Session is not in this project", code=ErrorCode.FORBIDDEN)
        ancestry: dict[str, Conversation | None] = {}
        conversation = await asyncio.to_thread(
            session_in_project,
            self._inputs.conversations,
            request.session_id,
            request.project_id,
            target_label_keys=_INTERRUPT_LABEL_KEYS,
            lineage_label_keys=ROUTING_LABEL_KEYS,
            ancestry=ancestry,
        )
        if conversation is None:
            raise OmnigentError("Session is not in this project", code=ErrorCode.FORBIDDEN)
        owner_id = None
        if self._app.state.permission_store is not None:
            owner = await asyncio.to_thread(
                self._inputs.conversations.get_session_owner_bounded,
                conversation.root_conversation_id,
            )
            if not owner.complete:
                raise OmnigentError(
                    "The session owner cannot be resolved within the grant limit",
                    code=ErrorCode.FORBIDDEN,
                )
            owner_id = owner.user_id
        context = InterruptContext(self._app, Headers(), owner_id, "", ancestry=ancestry)
        await handler(
            context, request.session_id, require_confirmed_stop=True, interrupt_target=conversation
        )
        return SessionInterruptReply(result="stopped")

    async def deliver(self, session_id: str, request: TurnDeliveryRequest) -> bool | None:
        if self._inputs is None or request.workspace_id != current_workspace_id():
            return False
        if request.user_id is not None and len(request.user_id) > 128:
            return False
        label_keys = tuple(sorted({CLOSED_LABEL_KEY, *(request.label_keys or ())}))
        conv = await asyncio.to_thread(
            self._inputs.conversations.get_conversation, session_id, label_keys=label_keys
        )
        if conv is None:
            return False
        if conv.project_id != request.project_id:
            return False
        if conv.archived or is_session_closed(conv.labels, conv.title, conversation_id=conv.id):
            return await asyncio.to_thread(
                factory_input_saved, self._inputs.conversations, session_id, request.stable_id
            )
        try:
            return await deliver_turn(
                self._app,
                self._inputs,
                conv,
                request.text,
                user_id=request.user_id,
                stable_id=request.stable_id,
                automatic=request.automatic,
                label_keys=label_keys,
                delivery_claim=request.delivery_claim,
                factory_delivery=True,
                factory_connection_delivery=request.connection_delivery,
                factory_level_cap=request.level_cap,
            )
        except FactoryDeliveryCollision:
            return True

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


class LocalManagedRoleSessionRequest(RoleSessionRequest):
    """Only a local project start can delegate its bind to the session creator."""

    expected_session_id: str | None = Field(exclude=True)


class LocalRoleSessionReply(RoleSessionReply):
    """The bind outcome shared by everyone joining this local create."""

    bound: bool = Field(exclude=True)


@dataclass
class _RoleStart:
    request: RoleSessionRequest
    task: asyncio.Task[RoleSessionReply] = field(init=False)
    completed_at: float | None = None
    shared: bool = False


async def finish_role_restart(
    source: Conversation, work: Coroutine[Any, Any, tuple[str, bool]]
) -> tuple[str, bool]:
    """Finish a role restart, and report it, if the caller disconnects.

    This keeps an unbound role's archive and start together; the session route also
    protects a bound role's stop and fork.
    """
    from omnigent.server.routes.sessions.routes_core import _finish_despite_cancellation

    return await _finish_despite_cancellation(work, name=f"replace-role-{source.id}")


async def finish_role_adoption(
    session_id: str, work: Coroutine[Any, Any, RoleSessionReply]
) -> RoleSessionReply:
    """Finish adopting a started role session, and report it, if the caller disconnects."""
    from omnigent.server.routes.sessions.routes_core import _finish_despite_cancellation

    return await _finish_despite_cancellation(work, name=f"adopt-role-{session_id}")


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

    async def discard(self, session_id: str) -> None:
        """Archive a private candidate, retaining and counting it if archival fails."""
        try:
            await self._discard(session_id)
        except Exception:
            _record_kept_role_session()
            _logger.warning("Failed to archive losing role session %s", session_id, exc_info=True)

    def _request(self, headers: list[tuple[bytes, bytes]]) -> Request:
        return Request({"type": "http", "app": self._app, "headers": headers, "query_string": b""})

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
        context = self._request([])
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
        if project is None or not factory_enabled(project.config):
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
            isinstance(request, LocalManagedRoleSessionRequest),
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
                    entry.task = asyncio.create_task(self._create(request, project))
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
                # Keep a lost bind available for discard, but never replay it to a later Start.
                existing = (
                    None
                    if isinstance(previous, LocalRoleSessionReply)
                    else await asyncio.to_thread(
                        self._conversations.get_conversation, previous.session_id
                    )
                )
                reusable = (
                    existing is not None
                    and not existing.archived
                    and not is_session_closed(
                        existing.labels, existing.title, conversation_id=existing.id
                    )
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
            # bind() checks authority itself; check here whenever it did not run.
            if joined or not isinstance(result, LocalRoleSessionReply):
                try:
                    await self._validate_authority(request)
                except Exception:
                    # Revoked creates must not leave live candidates without a role binding.
                    if not entry.shared:
                        await self.discard(result.session_id)
                    raise
            return result.model_copy(update={"joined": joined})

    async def _validate_authority(self, request: RoleSessionRequest) -> None:
        if current_account_user() is not None:
            permissions = self._app.state.permission_store
            if permissions is None:
                raise OmnigentError(
                    "Account authority is unavailable", code=ErrorCode.UNAUTHORIZED
                )
            await asyncio.to_thread(permissions.validate_account_authority, request.user_id)

    def _finished(
        self, key: tuple[Any, ...], entry: _RoleStart, task: asyncio.Task[RoleSessionReply]
    ) -> None:
        reply = None if task.cancelled() or task.exception() is not None else task.result()
        with self._starts_lock:
            if self._starts.get(key) is entry:
                # A later start must not replay a successful bind after it was released.
                if reply is None or (isinstance(reply, LocalRoleSessionReply) and reply.bound):
                    del self._starts[key]
                else:
                    entry.completed_at = time.monotonic()

    async def _create(self, request: RoleSessionRequest, project: Project) -> RoleSessionReply:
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
        context = self._request(headers)
        context.state.role_project = project
        # Set after the create's reserved-label check, as the identity's own labels are.
        context.state.role_launch_labels = identity_launch_label_updates(
            request.fields.get("labels")
        )
        outcome: LocalRoleSessionReply | None = None
        if isinstance(request, LocalManagedRoleSessionRequest):
            from omnigent.factory.identity_sessions import bind_role_session

            factory = self._app.state.factory
            expected = request.expected_session_id

            async def bind(session_id: str) -> bool:
                nonlocal outcome
                # After the create's own checks, so their errors come first, and before the bind.
                await self._validate_authority(request)
                bound = await bind_role_session(
                    factory, request.project_id, request.identity_id, expected, session_id
                )
                outcome = LocalRoleSessionReply(session_id=session_id, joined=False, bound=bound)
                return bound

            context.state.bind_role_session = bind

        try:
            session = await self._app.state.session_create(
                context,
                request.user_id,
                body,
                identity_source=request.identity_source,
                role_session=request,
            )
        except (Exception, asyncio.CancelledError):
            # Internal create rollback deletes the session without running delete hooks.
            if outcome is not None and outcome.bound:
                await to_thread_joined(
                    self._app.state.factory.identities.release_active_session,
                    request.project_id,
                    request.identity_id,
                    outcome.session_id,
                )
            raise
        return outcome or RoleSessionReply(session_id=session.id, joined=False)
