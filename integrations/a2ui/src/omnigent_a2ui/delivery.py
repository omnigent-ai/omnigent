"""Deliver A2UI surface actions to the agent as messages, and recover lost deliveries.

A message is framed by :func:`~omnigent_a2ui.actions.frame_action_message` and
posted as a synthetic user message under a stable id derived from the
``action_id``, so a retry reuses identical content. The sweep recovers claims
whose delivery never completed: a tool-result claim the runner didn't
acknowledge and whose output isn't in the transcript is redelivered as a
message, and a message that failed to post is retried. A session that won't
take the message, such as a closed one or one that records the message without
accepting it, drops the action at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import now_epoch
from omnigent.entities import FunctionCallOutputData
from omnigent.stores.conversation_store import ConversationStore
from omnigent_a2ui.actions import Submission, display_submitter, frame_action_message
from omnigent_a2ui.service import Producer
from omnigent_a2ui.stores.action_store import MAX_DELIVERY_AGE_S, A2uiActionStore, ActionRow
from omnigent_a2ui.stores.surface_store import A2uiSurfaceStore, SurfaceRow

if TYPE_CHECKING:
    from omnigent.runner.routing import RunnerRouter
    from omnigent.stores.agent_store import AgentStore

_logger = logging.getLogger(__name__)

# Recent tool outputs searched for a claimed action's id, in each session searched.
OUTPUT_SEARCH_LIMIT = 200
# Newest child sessions searched too: a native subagent calls through its parent's
# relay, so its waiter is the parent's, while its output lands in its own session.
CHILD_SEARCH_LIMIT = 20
SWEEP_INTERVAL_S = 10.0
# Most actions one sweep handles.
SWEEP_BATCH = 100


class MessageRefused(Exception):
    """Raised by a :class:`DeliverMessage` whose session won't take the message: it is
    closed, another author's message holds its stable id, or it recorded the message
    without accepting it (a native terminal that can't start), where a retry would add
    another copy."""


class DeliverMessage(Protocol):
    """Posts a synthetic user message to a session; ``True`` once dispatched.

    ``False`` is a failure worth retrying; :class:`MessageRefused` is final.
    """

    def __call__(
        self, session_id: str, text: str, *, created_by: str | None, stable_id: str
    ) -> Awaitable[bool]: ...


@dataclass(frozen=True)
class DeliveryDeps:
    """What delivery needs: the ledger, the registry, the transcript and a poster."""

    actions: A2uiActionStore
    surfaces: A2uiSurfaceStore
    conversation_store: ConversationStore
    deliver_message: DeliverMessage


def action_stable_id(action_id: str) -> str:
    """The 32-hex stable id of an action's message, the same on every retry."""
    return hashlib.sha256(f"a2ui-action:{action_id}".encode()).hexdigest()[:32]


def surface_attribution(surface: SurfaceRow) -> tuple[str, Producer]:
    """The title and producer a message credits a surface's text to."""
    producer = Producer(kind=surface.producer_kind, name=surface.producer_name)  # type: ignore[arg-type]
    return surface.title, producer


def submission_message_text(
    sub: Submission,
    surface: SurfaceRow,
    *,
    submitted_by: str | None,
    field_labels: dict[str, str],
    may_duplicate: bool,
) -> str:
    """The host-generated message delivering a submission on ``surface``."""
    title, producer = surface_attribution(surface)
    return frame_action_message(
        submitted_by=display_submitter(submitted_by),
        title=title,
        producer=producer,
        action=sub,
        field_labels=field_labels,
        may_duplicate=may_duplicate,
    )


def action_message_text(action: ActionRow, surface: SurfaceRow) -> str:
    """The host-generated message for an action, fixed by its ledger row."""
    return submission_message_text(
        action.submission(),
        surface,
        submitted_by=action.submitted_by,
        field_labels=action.field_labels,
        may_duplicate=action.may_duplicate,
    )


async def deliver_action_as_message(
    action: ActionRow, *, surface: SurfaceRow, deps: DeliveryDeps
) -> bool:
    """Post the action's message once and mark it delivered; ``False`` leaves it for a retry.

    ``action`` carries the caller's lease; one that passed to another
    deliverer leaves the outcome to that deliverer.
    """
    try:
        posted = await deps.deliver_message(
            action.session_id,
            action_message_text(action, surface),
            created_by=action.submitted_by,
            stable_id=action_stable_id(action.action_id),
        )
    except MessageRefused as refused:
        given_up = await asyncio.to_thread(
            deps.actions.give_up,
            action.session_id,
            action.action_id,
            lease=action.lease,
        )
        if given_up:
            _logger.warning(
                "a2ui: dropping action %s of session %s: %s",
                action.action_id,
                action.session_id,
                refused,
            )
        else:
            _logger.info("a2ui: action %s lease passed to another deliverer", action.action_id)
        return False
    if posted:
        held = await asyncio.to_thread(
            deps.actions.mark_delivered,
            action.session_id,
            action.action_id,
            "message",
            lease=action.lease,
        )
    else:
        status = await asyncio.to_thread(
            deps.actions.defer_delivery,
            action.session_id,
            action.action_id,
            lease=action.lease,
        )
        held = status is not None
    if not held:
        _logger.info("a2ui: action %s lease passed to another deliverer", action.action_id)
    return posted


async def deliver_action(action: ActionRow, deps: DeliveryDeps) -> bool:
    """Post a leased action as a message on its surface; ``False`` leaves it for a retry."""
    surface = await asyncio.to_thread(deps.surfaces.get, action.session_id, action.instance_id)
    if surface is None:
        _logger.warning(
            "a2ui: surface %s of action %s is gone; retrying later",
            action.instance_id,
            action.action_id,
        )
        return False
    return await deliver_action_as_message(action, surface=surface, deps=deps)


def _returns_action(output: str, waiter_id: str, action_id: str) -> bool:
    """Whether a tool output is the ``action`` result of ``waiter_id`` carrying ``action_id``.

    A native harness may record an MCP result as its list of text blocks.
    """
    try:
        result = json.loads(output)
    except ValueError:
        return False
    if isinstance(result, list):
        return any(
            isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
            and _returns_action(block["text"], waiter_id, action_id)
            for block in result
        )
    if not isinstance(result, dict) or result.get("status") != "action":
        return False
    action = result.get("action")
    return (
        result.get("waiter_id") == waiter_id
        and isinstance(action, dict)
        and action.get("action_id") == action_id
    )


class A2uiDeliverySweeper:
    """Periodically recovers action deliveries whose claim expired."""

    def __init__(
        self,
        deps: DeliveryDeps,
        *,
        interval_s: float = SWEEP_INTERVAL_S,
        clock: Callable[[], int] = now_epoch,
    ) -> None:
        self._deps = deps
        self._interval_s = interval_s
        self._clock = clock
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Run the sweep in the background until :meth:`stop`."""
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="a2ui-delivery-sweeper")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def run_once(self, now: int) -> None:
        """Recover every action due by ``now``.

        An expired tool-result claim whose output is in the transcript is
        delivered; one without is redelivered as a message noting it may
        duplicate the tool result. A due message is posted again. Waiters a dead
        runner left open close once they expire.
        """
        await asyncio.to_thread(self._deps.actions.close_expired_waiters, now, SWEEP_BATCH)
        for _ in range(SWEEP_BATCH):
            # Lease one action at a time, right before handling it, so a slow post
            # can't let the leases of actions queued behind it lapse.
            due = await asyncio.to_thread(self._deps.actions.claim_due_actions, now, 1)
            if not due:
                return
            [action] = due
            # The sweep runs across workspaces; each action is handled in its own.
            with workspace_scope(action.workspace_id):
                try:
                    await self._recover(action, now)
                except Exception:
                    _logger.warning(
                        "a2ui: recovering action %s of session %s failed",
                        action.action_id,
                        action.session_id,
                        exc_info=True,
                    )

    async def _recover(self, action: ActionRow, now: int) -> None:
        deps = self._deps
        if (
            await asyncio.to_thread(deps.conversation_store.get_conversation, action.session_id)
            is None
        ):
            # Nobody can receive it; retrying would repeat forever.
            _logger.info(
                "a2ui: dropping action %s of deleted session %s",
                action.action_id,
                action.session_id,
            )
            await asyncio.to_thread(deps.actions.discard, action.session_id, action.action_id)
            return
        if action.delivery == "tool_result":
            if await asyncio.to_thread(self._tool_output_recorded, action):
                await asyncio.to_thread(
                    deps.actions.mark_delivered,
                    action.session_id,
                    action.action_id,
                    "tool_result",
                    lease=action.lease,
                )
                return
        if now - action.created_at >= MAX_DELIVERY_AGE_S:
            # A failure that keeps recurring this long, e.g. no runner, isn't going away.
            if await asyncio.to_thread(
                deps.actions.give_up,
                action.session_id,
                action.action_id,
                lease=action.lease,
            ):
                _logger.warning(
                    "a2ui: dropping action %s of session %s: undelivered after %d s",
                    action.action_id,
                    action.session_id,
                    MAX_DELIVERY_AGE_S,
                )
            return
        if action.delivery == "tool_result":
            converted = await asyncio.to_thread(
                deps.actions.redeliver_as_message,
                action.session_id,
                action.action_id,
                may_duplicate=True,
                lease=action.lease,
            )
            if converted is None:
                return
            action = converted
        await deliver_action(action, deps)

    def _tool_output_recorded(self, action: ActionRow) -> bool:
        """Whether a recent tool output is the waiting render's result returning this action.

        Searches the session, then its newest child sessions.
        """
        if action.waiter_id is None:
            return False
        if self._returns_in(action.session_id, action.waiter_id, action.action_id):
            return True
        children = self._deps.conversation_store.list_child_conversation_ids_page(
            action.session_id, limit=CHILD_SEARCH_LIMIT
        )
        return any(
            self._returns_in(child_id, action.waiter_id, action.action_id)
            for child_id, _ in children
        )

    def _returns_in(self, session_id: str, waiter_id: str, action_id: str) -> bool:
        """Whether one of the session's recent tool outputs returns the waiter's action."""
        outputs = self._deps.conversation_store.list_items(
            session_id, limit=OUTPUT_SEARCH_LIMIT, order="desc", type="function_call_output"
        ).data
        return any(
            isinstance(item.data, FunctionCallOutputData)
            and _returns_action(item.data.output, waiter_id, action_id)
            for item in outputs
        )

    async def _run(self) -> None:
        while True:
            try:
                await self.run_once(self._clock())
            except Exception:
                _logger.warning("a2ui: delivery sweep failed", exc_info=True)
            await asyncio.sleep(self._interval_s)


def open_delivery(
    conversation_store: ConversationStore,
    *,
    runner_router: RunnerRouter | None,
    agent_store: AgentStore | None,
) -> DeliveryDeps | None:
    """Delivery over the stores beside the session metadata, or ``None`` without them.

    Messages go through the server's synthetic user message path.
    """
    location = getattr(conversation_store, "storage_location", None)
    if not isinstance(location, str) or not location:
        return None

    async def deliver(
        session_id: str, text: str, *, created_by: str | None, stable_id: str
    ) -> bool:
        # Imported per call so the A2UI package stays out of the server's import graph.
        from omnigent.server.routes import sessions

        try:
            return await sessions.deliver_synthetic_user_message(
                session_id,
                text,
                created_by=created_by,
                stable_id=stable_id,
                conversation_store=conversation_store,
                runner_router=runner_router,
                agent_store=agent_store,
                # The values are the user's input, so a closed session refuses them.
                # Their input policies ran when the action was accepted.
                refuse_closed=True,
            )
        except sessions.SyntheticMessageRefused as refused:
            raise MessageRefused(refused.reason) from None
        except sessions.SyntheticMessageNotAccepted:
            raise MessageRefused(
                "the session recorded the message without accepting it; a retry would copy it"
            ) from None

    return DeliveryDeps(
        actions=A2uiActionStore(location),
        surfaces=A2uiSurfaceStore(location),
        conversation_store=conversation_store,
        deliver_message=deliver,
    )


def start_background(
    app: Any,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    agent_store: AgentStore | None,
) -> Callable[[], Awaitable[None]]:
    """Start the delivery sweeper; returns the coroutine function that stops it.

    Puts the delivery deps on ``app.state.a2ui_delivery`` (``None`` without the
    registry database) for the action routes.
    """
    deps = open_delivery(conversation_store, runner_router=runner_router, agent_store=agent_store)
    app.state.a2ui_delivery = deps
    if deps is None:
        return _nothing_to_stop
    sweeper = A2uiDeliverySweeper(deps)
    sweeper.start()
    return sweeper.stop


async def _nothing_to_stop() -> None:
    return None
