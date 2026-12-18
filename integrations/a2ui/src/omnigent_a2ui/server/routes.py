"""Routes for the A2UI surfaces agents render in a session's transcript."""

from __future__ import annotations

import asyncio
import functools
import logging
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from omnigent.runtime import session_stream
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, AuthProvider
from omnigent.server.routes._auth_helpers import get_user_id, require_access_and_level
from omnigent.server.schemas import (
    A2uiAcceptedSurface,
    A2uiAckRequest,
    A2uiAckResponse,
    A2uiActionAcceptedEvent,
    A2uiActionReceipt,
    A2uiActionRejectionResponse,
    A2uiActionRequest,
    A2uiCloseRequest,
    A2uiCloseResponse,
    A2uiErrorResponse,
    A2uiMutationsResponse,
    A2uiReleaseRequest,
    A2uiReleaseResponse,
    A2uiRenderRequest,
    A2uiRenderResponse,
    A2uiWaitAction,
    A2uiWaitRequest,
    A2uiWaitResponse,
)
from omnigent.stores import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.session_lifecycle import is_session_closed
from omnigent_a2ui.actions import (
    A2uiActionError,
    Submission,
    action_summary,
    display_submitter,
    field_labels,
    validate_submission,
)
from omnigent_a2ui.delivery import (
    DeliveryDeps,
    deliver_action,
    submission_message_text,
    surface_attribution,
)
from omnigent_a2ui.protocol import (
    MAX_ACTION_BYTES,
    MAX_INSTANCE_MUTATIONS,
    VALIDATION_FAILED,
    WAIT_HARD_CAP_S,
    A2uiValidationError,
    ComponentIndex,
)
from omnigent_a2ui.server.limits import (
    CLOSE_BODY_MAX_BYTES,
    RENDER_BODY_MAX_BYTES,
    a2ui_enabled,
    limited_post,
)
from omnigent_a2ui.service import A2uiService, Producer, stable_item_id
from omnigent_a2ui.stores.action_store import (
    A2uiActionStore,
    AcceptResult,
    ActionRow,
    IndexOutdatedError,
)
from omnigent_a2ui.stores.surface_store import SurfaceRow
from omnigent_a2ui.waiters import WaiterSignals, wait_for_action

WAIT_UNSUPPORTED = "WAIT_UNSUPPORTED"
_ERRORS: dict[int | str, dict[str, Any]] = {
    413: {"model": A2uiErrorResponse, "description": "The request body is too large."},
    422: {"model": A2uiErrorResponse, "description": "The A2UI request was rejected."},
}
_ACTION_ERRORS: dict[int | str, dict[str, Any]] = {
    status: {"model": A2uiActionRejectionResponse, "description": description}
    for status, description in (
        (403, "The surface is display-only, or an input policy denied the action."),
        (404, "No such surface instance."),
        (
            409,
            "The session or surface is closed, the surface changed, the button was already"
            " used, or the action_id names a different action.",
        ),
        (413, "The action context is too large."),
        (422, "The component doesn't declare the action, or its context doesn't match."),
        (503, "The session's input policies couldn't be checked; retry."),
    )
}
# A waiter outlives the longest wait by this much, so a slow /wait still finds it open.
_WAITER_GRACE_S = 60
# Reloads of the component index when the surface commits a revision during an accept.
_INDEX_RELOADS = 3
# Largest action request body, 16 KiB: the context cap plus room for the other fields.
ACTION_BODY_MAX_BYTES = MAX_ACTION_BYTES + 4 * 1024
# Largest /wait or /release request body.
WAITER_BODY_MAX_BYTES = 4 * 1024
# Strong references to in-flight message deliveries.
_BACKGROUND_TASKS: set[asyncio.Task[None]] = set()
_logger = logging.getLogger(__name__)


def _service(request: Request) -> A2uiService:
    if not a2ui_enabled(request):
        raise HTTPException(status_code=404, detail="A2UI surfaces are not enabled on this server")
    return request.app.state.a2ui_service


def _rejected(error: A2uiValidationError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"error": error.to_dict()})


def _action_rejected(error: A2uiActionError) -> JSONResponse:
    return JSONResponse(status_code=error.status, content={"error": error.to_dict()})


def _action_store(service: A2uiService) -> A2uiActionStore:
    if service.action_store is None:
        raise HTTPException(status_code=404, detail="A2UI actions are not enabled on this server")
    return service.action_store


def _signals(request: Request) -> WaiterSignals:
    signals = getattr(request.app.state, "a2ui_waiter_signals", None)
    if signals is None:
        signals = WaiterSignals()
        request.app.state.a2ui_waiter_signals = signals
    return signals


async def _session_closed(conversation_store: ConversationStore, session_id: str) -> bool:
    """Whether the session is closed to new input, or gone."""
    conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    return conv is None or is_session_closed(conv.labels, conv.title)


async def _action_status(actions: A2uiActionStore, session_id: str, action_id: str) -> str | None:
    action = await asyncio.to_thread(actions.get_action, session_id, action_id)
    return None if action is None else action.status


async def _check_input_policy(
    request: Request,
    conversation_store: ConversationStore,
    session_id: str,
    sub: Submission,
    surface: SurfaceRow,
    index: ComponentIndex,
    submitted_by: str | None,
) -> None:
    """Run the session's input policies on the message the action would become.

    Both deliveries reach the agent as the user's input, so both are checked,
    once, before the button is used.

    :raises A2uiActionError: 403 ``POLICY_DENIED``, or 503 ``POLICY_UNAVAILABLE``
        when the policies can't be checked, which leaves the button to retry.
    """
    text = submission_message_text(
        sub,
        surface,
        submitted_by=submitted_by,
        field_labels=field_labels(index),
        may_duplicate=False,
    )
    from omnigent.server.routes import sessions

    try:
        await sessions.check_synthetic_input_policy(
            session_id,
            text,
            created_by=submitted_by,
            conversation_store=conversation_store,
            agent_store=getattr(request.app.state, "agent_store", None),
            runner_router=getattr(request.app.state, "runner_router", None),
        )
    except sessions.SyntheticMessageRefused as refused:
        raise A2uiActionError(403, "POLICY_DENIED", refused.reason) from None
    except sessions.SyntheticInputUnchecked as unchecked:
        raise A2uiActionError(
            503, "POLICY_UNAVAILABLE", f"{unchecked.reason}; retry shortly"
        ) from None


async def _accept(
    request: Request,
    conversation_store: ConversationStore,
    service: A2uiService,
    session_id: str,
    instance_id: str,
    sub: Submission,
    submitted_by: str | None,
    *,
    session_closed: bool,
) -> AcceptResult:
    """Check the action against the committed revision's index, then record it.

    The input policies run between the ledger's checks and the record, on the
    index the action is recorded against, so a press the ledger refuses never
    reaches them and only an exact retry skips them. A revision committed in
    between reloads the index and runs them again.
    """
    actions = _action_store(service)
    for _ in range(_INDEX_RELOADS):
        found = await asyncio.to_thread(service.current_index, session_id, instance_id)
        try:
            if found is None:
                # No committed revision: accept answers an exact retry, or refuses.
                return await asyncio.to_thread(
                    actions.accept, session_id, instance_id, sub, submitted_by, index_revision=-1
                )
            row, index = found
            checks: dict[str, Any] = {
                "index_revision": row.committed_revision,
                "validate": functools.partial(validate_submission, index, sub),
                "session_closed": session_closed,
            }
            retried = await asyncio.to_thread(
                actions.check, session_id, instance_id, sub, submitted_by, **checks
            )
            if retried is not None:
                return retried
            await _check_input_policy(
                request, conversation_store, session_id, sub, row, index, submitted_by
            )
            return await asyncio.to_thread(
                actions.accept,
                session_id,
                instance_id,
                sub,
                submitted_by,
                field_labels=field_labels(index),
                **checks,
            )
        except IndexOutdatedError:
            continue
    found = await asyncio.to_thread(service.current_index, session_id, instance_id)
    revision = 0 if found is None else found[0].committed_revision
    states = await asyncio.to_thread(actions.action_states, session_id, {instance_id: revision})
    raise A2uiActionError(
        409,
        "STALE_REVISION",
        "the surface keeps changing; retry",
        details={"revision": revision, "action_cursor": states[instance_id][0]},
    )


def register_a2ui_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> None:
    """Register the A2UI render, close and history endpoints."""

    async def require(request: Request, session_id: str, level: int) -> None:
        access = await require_access_and_level(
            get_user_id(request, auth_provider),
            session_id,
            level,
            permission_store,
            conversation_store,
        )
        # Without a permission store the check reads nothing, so confirm the session.
        if access.conversation is None and (
            await asyncio.to_thread(conversation_store.get_conversation, session_id) is None
        ):
            raise HTTPException(status_code=404, detail="No such session")

    @limited_post(
        router,
        "/sessions/{session_id}/a2ui/render",
        max_body_bytes=RENDER_BODY_MAX_BYTES,
        response_model=A2uiRenderResponse,
        responses=_ERRORS,
    )
    async def render_surfaces(
        request: Request, session_id: str, body: A2uiRenderRequest
    ) -> A2uiRenderResponse | JSONResponse:
        """Validate and record a batch of A2UI messages from an agent's tool call.

        Requires session edit access and the ``a2ui`` feature. A retry with the
        same ``op_id`` returns the original result without new items.
        """
        service = _service(request)
        await require(request, session_id, LEVEL_EDIT)
        try:
            if body.producer.kind != "tool":
                raise A2uiValidationError(
                    VALIDATION_FAILED, "this route accepts only tool producers"
                )
            waiter_hook = None
            if body.wait:
                if service.action_store is None:
                    raise A2uiValidationError(
                        WAIT_UNSUPPORTED, "wait=true isn't available on this server"
                    )
                waiter_hook = service.action_store.waiter_hook(
                    session_id=session_id, expires_in_s=WAIT_HARD_CAP_S + _WAITER_GRACE_S
                )
            accepted, waiter_id = await service.accept_render(
                session_id=session_id,
                messages=body.messages,
                op_id=body.op_id,
                producer=Producer(kind="tool", name=body.producer.name),
                owner_invocation_id=body.owner_invocation_id,
                waiter_hook=waiter_hook,
            )
        except A2uiValidationError as error:
            return _rejected(error)
        return A2uiRenderResponse(
            surfaces=[A2uiAcceptedSurface(**asdict(surface)) for surface in accepted],
            waiter_id=waiter_id,
        )

    @limited_post(
        router,
        "/sessions/{session_id}/a2ui/surfaces/close",
        max_body_bytes=CLOSE_BODY_MAX_BYTES,
        response_model=A2uiCloseResponse,
        responses=_ERRORS,
    )
    async def close_surface(
        request: Request, session_id: str, body: A2uiCloseRequest
    ) -> A2uiCloseResponse | JSONResponse:
        """Close a session's live surface; it stays in the transcript, read-only.

        Requires session edit access and the ``a2ui`` feature.
        """
        service = _service(request)
        await require(request, session_id, LEVEL_EDIT)
        try:
            closed = await service.close_surface(
                session_id=session_id, surface_id=body.surface_id, op_id=body.op_id
            )
        except A2uiValidationError as error:
            return _rejected(error)
        return A2uiCloseResponse(
            instance_id=closed.instance_id, revision=closed.revision, item_id=closed.item_id
        )

    @router.get(
        "/sessions/{session_id}/a2ui/surfaces/{instance_id}/mutations",
        response_model=A2uiMutationsResponse,
    )
    async def list_surface_mutations(
        request: Request, session_id: str, instance_id: str
    ) -> A2uiMutationsResponse:
        """An instance's mutation items in revision order, for clients to fold.

        Requires session read access and the ``a2ui`` feature. At most 201 items:
        the per-instance limit of 200 changes, then the closing item.
        """
        service = _service(request)
        await require(request, session_id, LEVEL_READ)
        row = await asyncio.to_thread(service.instance, session_id, instance_id)
        if row is None or row.committed_revision < 1:
            raise HTTPException(status_code=404, detail="No such surface instance")
        items = []
        for revision in range(1, min(row.committed_revision, MAX_INSTANCE_MUTATIONS + 1) + 1):
            item = await asyncio.to_thread(
                conversation_store.get_item,
                session_id,
                stable_item_id(session_id, instance_id, revision),
            )
            if item is not None:
                items.append(item.to_api_dict())
        return A2uiMutationsResponse(instance_id=instance_id, items=items)

    async def deliver(request: Request, action: ActionRow) -> None:
        """Post the action as a message; a failure is left to the recovery sweep."""
        # Set by the delivery sweep's startup alongside the routes.
        deps: DeliveryDeps | None = getattr(request.app.state, "a2ui_delivery", None)
        if deps is None:
            return
        try:
            await deliver_action(action, deps)
        except Exception:
            _logger.warning("a2ui: delivering action %s failed", action.action_id, exc_info=True)

    @limited_post(
        router,
        "/sessions/{session_id}/a2ui/surfaces/{instance_id}/actions",
        max_body_bytes=ACTION_BODY_MAX_BYTES,
        response_model=A2uiActionReceipt,
        responses=_ACTION_ERRORS,
    )
    async def submit_action(
        request: Request, session_id: str, instance_id: str, body: A2uiActionRequest
    ) -> A2uiActionReceipt | JSONResponse:
        """Accept a user's action on a live surface and route it to the agent.

        Requires session edit access and the ``a2ui`` feature. An open
        ``wait=true`` waiter receives the action as its tool result; otherwise
        it is delivered as a message. A retry with the same ``action_id``
        returns the original receipt.
        """
        service = _service(request)
        await require(request, session_id, LEVEL_EDIT)
        actions = _action_store(service)
        sub = Submission(
            action_id=body.action_id,
            revision=body.revision,
            component_id=body.component_id,
            name=body.name,
            context=body.context,
        )
        submitted_by = get_user_id(request, auth_provider)
        session_closed = await _session_closed(conversation_store, session_id)
        try:
            result = await _accept(
                request,
                conversation_store,
                service,
                session_id,
                instance_id,
                sub,
                submitted_by,
                session_closed=session_closed,
            )
        except A2uiActionError as error:
            return _action_rejected(error)
        if result.retried:
            # A retry of an action withdrawn when the session closed during its accept.
            withdrawn = result.action.status == "undeliverable" and await _session_closed(
                conversation_store, session_id
            )
        else:
            # The session closed while the action was being recorded. A wait that saw the
            # close has withdrawn it, or will: one that collected it just before may do so
            # after the read below, and the press then gets 200 for an action no one gets.
            withdrawn = await _session_closed(conversation_store, session_id) and (
                await asyncio.to_thread(
                    actions.give_up,
                    session_id,
                    sub.action_id,
                    lease=result.action.lease,
                )
                or await _action_status(actions, session_id, sub.action_id) == "undeliverable"
            )
        if withdrawn:
            return _action_rejected(
                A2uiActionError(
                    409,
                    "CLOSED",
                    "the session is closed",
                    details={
                        "revision": result.action.revision,
                        "action_cursor": result.action_cursor,
                    },
                )
            )
        if not result.retried:
            event = A2uiActionAcceptedEvent(
                type="a2ui.action.accepted",
                instance_id=instance_id,
                action_id=sub.action_id,
                component_id=sub.component_id,
                revision=sub.revision,
                action_cursor=result.action_cursor,
            )
            session_stream.publish(session_id, event.model_dump())
            if result.action.waiter_id is not None:
                _signals(request).notify(result.action.waiter_id)
            if result.action.delivery == "message":
                task = asyncio.create_task(deliver(request, result.action))
                _BACKGROUND_TASKS.add(task)
                task.add_done_callback(_BACKGROUND_TASKS.discard)
        return A2uiActionReceipt.model_validate(result.receipt)

    @limited_post(
        router,
        "/sessions/{session_id}/a2ui/waiters/{waiter_id}/wait",
        max_body_bytes=WAITER_BODY_MAX_BYTES,
        response_model=A2uiWaitResponse,
        responses={413: _ERRORS[413]},
    )
    async def wait_for_waiter_action(
        request: Request, session_id: str, waiter_id: str, body: A2uiWaitRequest
    ) -> A2uiWaitResponse:
        """Long-poll a ``wait=true`` render for the user's first action.

        Requires session edit access and the ``a2ui`` feature. Returns the
        action once one claims the waiter, at once if one already has. After
        ``timeout_s`` (capped at the server's wait limit) the waiter closes and
        ``still_open`` comes back; later actions arrive as messages.
        """
        service = _service(request)
        await require(request, session_id, LEVEL_EDIT)
        actions = _action_store(service)
        action = await wait_for_action(
            actions,
            _signals(request),
            session_id,
            waiter_id,
            timeout_s=min(body.timeout_s, WAIT_HARD_CAP_S),
            disconnected=request.is_disconnected,
            session_closed=lambda: _session_closed(conversation_store, session_id),
        )
        surface = (
            None
            if action is None
            else await asyncio.to_thread(service.instance, session_id, action.instance_id)
        )
        if action is None or surface is None:
            return A2uiWaitResponse(status="still_open")
        title, producer = surface_attribution(surface)
        return A2uiWaitResponse(
            status="action",
            action=A2uiWaitAction(
                action_id=action.action_id,
                surface_id=surface.surface_id,
                instance_id=action.instance_id,
                name=action.name,
                component_id=action.component_id,
                context=action.context,
                submitted_by=action.submitted_by,
                summary=action_summary(
                    submitted_by=display_submitter(action.submitted_by),
                    title=title,
                    producer=producer,
                    field_labels=action.field_labels,
                ),
            ),
            lease=action.lease,
        )

    @limited_post(
        router,
        "/sessions/{session_id}/a2ui/waiters/{waiter_id}/ack",
        max_body_bytes=WAITER_BODY_MAX_BYTES,
        response_model=A2uiAckResponse,
        responses={413: _ERRORS[413]},
    )
    async def acknowledge_waiter_action(
        request: Request, session_id: str, waiter_id: str, body: A2uiAckRequest
    ) -> A2uiAckResponse:
        """Record that the runner returned the waiter's action as its tool result.

        Requires session edit access and the ``a2ui`` feature. ``lease`` is the
        one ``/wait`` returned with the action. Without this, recovery looks for
        the tool output in the transcript, which some harnesses never record.
        """
        service = _service(request)
        await require(request, session_id, LEVEL_EDIT)
        actions = _action_store(service)
        delivered = await asyncio.to_thread(
            actions.acknowledge, session_id, waiter_id, lease=body.lease
        )
        return A2uiAckResponse(delivered=delivered)

    @limited_post(
        router,
        "/sessions/{session_id}/a2ui/waiters/{waiter_id}/release",
        max_body_bytes=WAITER_BODY_MAX_BYTES,
        response_model=A2uiReleaseResponse,
        responses={413: _ERRORS[413]},
    )
    async def release_waiter(
        request: Request, session_id: str, waiter_id: str, body: A2uiReleaseRequest
    ) -> A2uiReleaseResponse:
        """Close a waiter whose tool call ended, e.g. on interrupt.

        Requires session edit access and the ``a2ui`` feature. An action that
        had claimed the waiter never reached the agent as a tool result, so it
        is redelivered as a message with the same ``action_id``. With the
        ``lease`` of an ``ack`` the call sent, that delivery is taken back too.
        """
        service = _service(request)
        await require(request, session_id, LEVEL_EDIT)
        actions = _action_store(service)
        action = await asyncio.to_thread(
            actions.close_waiter, session_id, waiter_id, acknowledged_lease=body.lease
        )
        if action is not None:
            _logger.info(
                "a2ui: waiter %s released (%s); redelivering action %s",
                waiter_id,
                body.reason,
                action.action_id,
            )
            await deliver(request, action)
        return A2uiReleaseResponse(
            released=True, redelivered_action_id=None if action is None else action.action_id
        )
