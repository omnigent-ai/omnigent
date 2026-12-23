"""Accept startup messages into conversation history and recover them on the host's replica."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import random
import re
import time
import weakref
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Literal, NamedTuple
from uuid import NAMESPACE_URL, uuid4, uuid5

from starlette.datastructures import Headers

from omnigent.db.account_authority import account_authority_scope
from omnigent.db.db_models import LABEL_VALUE_MAX_LEN, current_workspace_id, workspace_scope
from omnigent.entities.conversation import (
    Conversation,
    ConversationItem,
    ErrorData,
    MessageData,
    NewConversationItem,
    SlashCommandData,
    StartupInputOptions,
)
from omnigent.errors import ErrorCode, OmnigentError, StaleCursorError
from omnigent.factory.session_messaging import MANAGER_TARGET_LABEL
from omnigent.inner._subprocess_lifecycle import await_joined, to_thread_joined
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runtime import pending_inputs
from omnigent.server.feature_flags import Feature, factory_may_be_enabled, resolve_feature_flags
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.permissions import ProjectSessionAccess, project_session_access_scope
from omnigent.server.scheduled.telemetry import (
    current_fire_stage,
    current_scheduled_run,
    log_delivery,
    log_prompt_sent,
    scheduled_run_scope,
    start_fire_stage,
)
from omnigent.server.schemas import ErrorDetail, SessionEventInput, SessionStartupInput
from omnigent.server.session_wake import start_session_wake
from omnigent.stores.automatic_updates import EXPIRED_AUTOMATIC_LABEL, parse_automatic_expiry
from omnigent.stores.conversation_store import (
    MAX_PENDING_INPUTS,
    PENDING_INPUT_RESPONSE_ID,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    STARTUP_FAILURE_LABEL_KEYS,
    STARTUP_FAILURE_SETTLED_BY_LABEL,
    STARTUP_LABEL,
    STARTUP_SETTLED_BY_LABEL,
    STARTUP_WITHDRAWN,
    ConversationNotFoundError,
    ConversationStore,
    DeliveryClaim,
    LabelChange,
    StartupAttemptSuperseded,
    runner_seen_is_fresh,
)
from omnigent.stores.factory_delivery import (
    FactoryDeliveryCollision,
    FactoryDeliveryDeferred,
    delivery_matches,
)
from omnigent.stores.host_store import host_is_live
from omnigent.util.backoff import retry_delay

_logger = logging.getLogger(__name__)
_WITHDRAWN_INPUT_NOTE = (
    "The message wasn't sent: the sandbox launch it was waiting for was withdrawn. Send it again."
)
_FAILED_INPUT_NOTE = (
    "The message could not be delivered: the sandbox it was waiting for failed to launch."
)
# How long a submitted native input holds back later messages awaiting its transcript
# echo, which never comes if the CLI takes it unrecorded (e.g. a TUI-only slash command).
# Matches the in-memory pending-input TTL and restarts while the runner reports it held.
_RECEIPT_TIMEOUT_S = 600.0
# How long a submitted input still awaiting its echo holds back the saved inputs behind
# it. After that they go out in order; its receipt watch still runs to _RECEIPT_TIMEOUT_S.
_RECEIPT_HOLD_S = 30.0
# "<item id>:<unix time>" of the input last submitted to a native harness, so its hold
# survives a server restart. Written only with saved-message delivery on.
SENT_AT_LABEL = "omnigent.startup.sent"
# A stored send time may run this far ahead of this server's clock before it is rejected.
_SEND_TIME_CLOCK_SKEW_S = 5.0
_UNCONFIRMED_INPUT_NOTE = (
    "The agent never confirmed it received this message. Check the terminal; "
    "if the agent didn't act on it, send it again."
)
# How many transcript items on each side of an undelivered input its snapshot names.
# Not every item renders, so clients place the message next to the nearest one they show.
_NEIGHBOR_ITEM_LIMIT = 20


# The labels that name a Slack manager's session and its watcher.
_MANAGER_LABELS = (SCHEDULED_TASK_ORIGIN_LABEL_KEY, MANAGER_TARGET_LABEL)


def _unlinked_manager_input(app: Any, conv: Any) -> bool:
    """Whether *conv* is a Slack manager's session whose watcher is gone or Factory is off."""
    from omnigent.factory.slack_manager_fire import manager_factory

    task_id = conv.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY)
    tasks = getattr(app.state, "scheduled_task_store", None)
    if not conv.labels.get(MANAGER_TARGET_LABEL) or not task_id or tasks is None:
        return False
    task = tasks.get(task_id)
    # Factory switched off while the sandbox started: the prompt is failed, and the next poll
    # with Factory on replaces the session so its first start carries any saved record.
    return task is None or task.state == "deleted" or manager_factory(app.state, task) is None


class _StartupStopped(Exception):
    """A stop cancelled the session's startup, so it settles the claimed input itself."""


def _unless_stopped(startup: str | None) -> str | None:
    """Keep the startup label as it is; refuse, rolling back the requeue, once a stop wrote it."""
    if startup == "cancelled":
        raise _StartupStopped
    return startup


class _StartupResumed(Exception):
    """The stopped queue was already closed by another caller."""


def _only_stopped(startup: str | None) -> str:
    """Fence repair transitions against messages saved after another caller closed the queue."""
    if startup != "cancelled":
        raise _StartupResumed
    return startup


class PendingInputRetryResult(NamedTuple):
    changed: bool
    waiting: bool


def catch_up_message(*, since: int, count: int, now: float, on_board: bool) -> str:
    """Replace automatic messages with a reminder to consult their source of truth."""
    minutes = max(1, round((now - since) / 60))
    started = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(since))
    return (
        f"Catch-up: this session couldn't receive messages for about {minutes} minute"
        f"{'' if minutes == 1 else 's'} (since {started}), so about {count} automatic update"
        f"{'' if count == 1 else 's'} (ticket digests, ticket updates or similar notices) "
        "were dropped instead of being delivered. Messages people typed and messages from "
        "other sessions were kept. "
        + (
            f"Re-read the board for tickets that changed since {started} before acting."
            if on_board
            else "Re-check the source of truth for anything those updates covered before acting."
        )
    )


def _feature_enabled(app: Any, feature: Feature) -> bool:
    flags = getattr(app.state, "feature_flags", None)
    if flags is None:
        flags = resolve_feature_flags({})
    return flags.enabled(feature)


def _persisted_send_time(raw_time: str) -> float | None:
    """
    A stored send time, or None when it is malformed or too far ahead of this clock.

    A time ahead of this clock, within the skew allowance, is clamped to now so it
    can't lengthen the hold.
    """
    try:
        sent_at = float(raw_time)
    except ValueError:
        return None
    now = time.time()
    if not math.isfinite(sent_at) or sent_at > now + _SEND_TIME_CLOCK_SKEW_S:
        return None
    return min(sent_at, now)


def failed_managed_launch_reason(conv: Conversation) -> str | None:
    """Read a hostless launch's durable failure; an empty string means legacy detail is absent."""
    if (
        conv.host_id is not None
        or conv.runner_id is not None
        or conv.labels.get(STARTUP_LABEL) != "failed"
    ):
        return None
    if conv.labels.get(STARTUP_FAILURE_SETTLED_BY_LABEL, "") != conv.labels.get(
        STARTUP_SETTLED_BY_LABEL, ""
    ):
        # An older replica settled a later launch without replacing these detail labels.
        return ""
    return "".join(conv.labels.get(key, "") for key in STARTUP_FAILURE_LABEL_KEYS)


def _settled_startup(conv: Conversation) -> str | None:
    """
    The terminal state a message saved now must settle with, if any.

    A withdrawn startup, or one a move failed, unless a later move has taken the
    session since. A create's failed launch is left to its own handling.
    """
    from omnigent.server.managed_hosts import is_move_claim

    state = conv.labels.get(STARTUP_LABEL)
    settled_by = conv.labels.get(STARTUP_SETTLED_BY_LABEL)
    if state == STARTUP_WITHDRAWN or (state == "failed" and settled_by is not None):
        if not is_move_claim(conv.runner_id) or conv.runner_id == settled_by:
            return state
    return None


# A new automatic kind is kept until it is added here.
EXPIRABLE_AUTOMATIC_KINDS = frozenset({"ticket_update", "stuck_tool_call"})


def automatic_kind(item: ConversationItem, session_id: str | None = None) -> str | None:
    """What sent a saved input nobody typed, e.g. ``"ticket_update"``, or ``None``."""
    if session_id is not None and item.id == initial_input_id(session_id):
        return None
    options = (
        item.data.startup_options
        if isinstance(item.data, (MessageData, SlashCommandData))
        else None
    )
    if options is None or options.scheduled_run is not None:
        return None
    return options.automatic


def initial_input_id(session_id: str) -> str:
    """Stable identity for a create request's first input."""
    return uuid5(NAMESPACE_URL, f"initial-input:{session_id}").hex


def input_content(item: ConversationItem) -> list[dict[str, Any]]:
    """Render a saved message or skill invocation as a pending bubble."""
    data = item.data.model_dump()
    if item.type == "slash_command":
        return [
            {"type": "input_text", "text": f"/{data['name']} {data.get('arguments', '')}".strip()}
        ]
    return data.get("content", [])


def _record_pending_input(session_id: str, item: ConversationItem) -> str:
    options = (
        item.data.startup_options
        if isinstance(item.data, (MessageData, SlashCommandData))
        else None
    )
    return pending_inputs.record(
        session_id,
        input_content(item),
        stable_id=item.id,
        created_by=item.created_by,
        origin=item.data.origin if isinstance(item.data, MessageData) else None,
        background_titles_enabled=bool(options and options.background_titles_enabled),
    )


async def restore_pending_inputs(
    store: ConversationStore, session_id: str
) -> list[ConversationItem]:
    """
    Restore native receipt matching after an AP restart, without submitting again.

    :returns: The session's saved inputs as listed, for callers in the same event.
    """
    saved_inputs = await asyncio.to_thread(store.list_pending_inputs, session_id)
    for item in saved_inputs:
        if (
            item.status == "incomplete"
            and pending_inputs.pending_id_for_stable_id(session_id, item.id) is None
        ):
            pending_id = _record_pending_input(session_id, item)
            # A receipt can settle this input after the list read and clear its
            # cache entry before record recreates it. Recheck after recording.
            saved = await asyncio.to_thread(store.get_item, session_id, item.id)
            if (
                saved is None
                or saved.response_id != PENDING_INPUT_RESPONSE_ID
                or saved.status != "incomplete"
            ):
                pending_inputs.resolve(session_id, pending_id)
                continue
            conv = await asyncio.to_thread(store.get_conversation, session_id)
            if conv is not None and conv.labels.get(STARTUP_LABEL) == "cancelled":
                pending_inputs.mark_interrupted(session_id, [pending_id])
    return saved_inputs


@dataclass
class StartupInputContext:
    """The accepted sender's identity, independent of the browser's lifetime."""

    app: Any
    headers: Headers
    user_id: str | None
    input_id: str
    submitted: bool = False
    #: The input row's created_at, so claims can address it by its full primary key.
    input_created_at: int | None = None
    factory_level_cap: int | None = None
    factory_source_session_id: str | None = None
    #: Set when a native continuation had closed the session's queue at the claim.
    deferred: bool = False
    # Automation can record a sender without being a person's input.
    user_authored: bool = False
    waiting_inputs: Sequence[ConversationItem] = ()

    async def is_disconnected(self) -> bool:
        return False

    async def factory_cap_enabled(
        self,
        store: ConversationStore,
        session_id: str,
        *,
        conversation: Conversation | None = None,
    ) -> bool:
        """Use the session owner's live gates, retaining the requester as author."""
        from omnigent.server.factory_turn_cap import deployment_enabled, enabled
        from omnigent.server.permissions import session_owner_id

        if self.factory_level_cap is None or not deployment_enabled(self.app):
            return False
        if conversation is None:
            conversation = await to_thread_joined(
                store.get_conversation, session_id, label_keys=()
            )
        if conversation is None:
            raise OmnigentError(
                "The capped session is no longer available", code=ErrorCode.FORBIDDEN
            )
        owner = await to_thread_joined(
            session_owner_id,
            store,
            getattr(self.app.state, "permission_store", None),
            conversation,
        )
        return enabled(self.app, owner)

    async def claim(
        self,
        store: ConversationStore,
        session_id: str,
        *,
        conversation: Conversation | None = None,
    ) -> bool:
        # Leave the row queued throughout launch, authorization and policy checks.
        # A submitted native input is never replayed without its transcript receipt.
        from omnigent.server.factory_turn_cap import (
            cap_not_preserved,
            inputs_closed,
            write_with_input_cap,
        )

        start_fire_stage("input_claim", session_id=session_id)
        # Read before the transition, so a switch that can't be read leaves the input queued.
        capped = await self.factory_cap_enabled(store, session_id, conversation=conversation)
        claimed: list[bool] = []

        def transition(**changes: Any) -> bool:
            won = store.transition_pending_input(
                session_id,
                self.input_id,
                expected="in_progress",
                status="incomplete",
                created_at=self.input_created_at,
                **changes,
            )
            claimed[:] = [won]
            return won

        try:
            if capped and self.factory_level_cap is not None:
                try:
                    won = await write_with_input_cap(
                        store,
                        session_id,
                        self.input_id,
                        self.factory_level_cap,
                        transition,
                    )
                except OmnigentError as error:
                    if error.code != ErrorCode.FACTORY_ROUTER_UNAVAILABLE:
                        raise
                    self.deferred = True
                    return False
            else:
                won = await to_thread_joined(transition)
        except BaseException:
            # A cancel can land after this claim committed: put back only the input it won,
            # unless a stop cancelled the session's startup, which settles that input itself.
            won_claim = bool(claimed) and claimed[-1]
            try:
                if won_claim:
                    await self._requeue_unless_stopped(store, session_id)
            except _StartupStopped:
                pass  # The stop that cancelled startup settles this input.
            except Exception:
                # The original cancel or error still propagates; this input expires as before.
                _logger.warning(
                    "Could not requeue input %s for session %s",
                    self.input_id,
                    session_id,
                    exc_info=True,
                )
            raise
        if won and self.factory_level_cap is not None and not capped:
            # Caps were switched off while the capped input waited, so it fails, not runs uncapped.
            await self._unclaim(store, session_id)
            raise cap_not_preserved()
        # ``capped`` implies a cap; the repeated check narrows its type.
        if won and capped and self.factory_level_cap is not None:
            try:
                # Read after the transition, as a continuation reads the inputs after
                # closing the queue, so one of them always sees the other.
                self.deferred = await to_thread_joined(inputs_closed, store, session_id)
            except BaseException:
                self.deferred = False
                await self._unclaim(store, session_id)
                raise
            if self.deferred:
                # The terminal is moving to a new session, which this input must not
                # reach uncapped: it stays queued, capped, in this session.
                _logger.warning(
                    "Capped input %s for session %s waits: the session is moving to a "
                    "new conversation",
                    self.input_id,
                    session_id,
                )
                await self._unclaim(store, session_id)
                won = False
        self.submitted = won
        if self.submitted:
            start_fire_stage("prompt_send", session_id=session_id)
        return self.submitted

    async def _requeue_unless_stopped(self, store: ConversationStore, session_id: str) -> None:
        """Put the input back unless a stop cancelled startup, in one conversation-locked write."""
        await to_thread_joined(
            store.transition_pending_input,
            session_id,
            self.input_id,
            expected="incomplete",
            status="in_progress",
            created_at=self.input_created_at,
            label_change=LabelChange(STARTUP_LABEL, _unless_stopped),
        )

    async def _unclaim(self, store: ConversationStore, session_id: str) -> None:
        """Put the unsent input back in the queue, so it fails or waits as if never claimed."""
        await to_thread_joined(
            store.transition_pending_input,
            session_id,
            self.input_id,
            expected="incomplete",
            status="in_progress",
            created_at=self.input_created_at,
        )


@dataclass(kw_only=True)
class InterruptContext(StartupInputContext):
    """Rows loaded while checking project membership for this interrupt."""

    ancestry: dict[str, Conversation | None]


StartupDispatch = Callable[
    [StartupInputContext, str, SessionEventInput], Coroutine[Any, Any, dict[str, bool | str]]
]


_services: weakref.WeakSet[ManagedStartupInputs] = weakref.WeakSet()


def wake_startup_worker(host_id: str) -> None:
    """Prompt a running host worker to look for the next saved input now."""
    key = (current_workspace_id(), host_id)
    for service in _services:
        entry = service._workers.get(key)
        if entry is not None:
            entry[2].set()


def _saved_input_waits_behind(items: list[ConversationItem], position: int) -> bool:
    """Whether a saved input queued after *position* is waiting to go out."""
    return any(item.status == "in_progress" for item in items[position + 1 :])


def awaits_saved_echo(item: ConversationItem | None) -> bool:
    """Whether *item* is a saved input that was submitted and still awaits its transcript echo."""
    return (
        item is not None
        and item.status == "incomplete"
        and item.response_id == PENDING_INPUT_RESPONSE_ID
    )


def session_inputs(app: Any) -> ManagedStartupInputs | None:
    """The queue for existing sessions, including deployments without managed launches."""
    return getattr(app.state, "session_inputs", None) or getattr(app.state, "startup_inputs", None)


def forget_factory_idle(session_id: str) -> None:
    """Remove a session starting a turn or being archived from local idle sets."""
    key = (current_workspace_id(), session_id)
    for service in _services:
        if key in service._factory_idle and service._factory_idle_loop is not None:
            service._factory_idle_loop.call_soon_threadsafe(service._forget_factory_idle, key)


async def deliver_turn(
    app: Any,
    inputs: ManagedStartupInputs,
    conv: Conversation,
    text: str,
    *,
    user_id: str | None,
    stable_id: str,
    automatic: str | None = None,
    label_keys: tuple[str, ...] | None = None,
    delivery_claim: DeliveryClaim | None = None,
    factory_delivery: bool = False,
) -> bool | None:
    """Accept a turn, preserving the delivered/saved, drop and retry results."""
    result = await deliver_turn_result(
        app,
        inputs,
        conv,
        text,
        user_id=user_id,
        stable_id=stable_id,
        automatic=automatic,
        label_keys=label_keys,
        delivery_claim=delivery_claim,
        factory_delivery=factory_delivery,
    )
    return True if isinstance(result, str) else result


def _wake_held_turn(app: Any, inputs: ManagedStartupInputs, conv: Conversation) -> None:
    """Start a background wake for a turn held for its sleeping host, deduped per session."""
    start_session_wake(
        conv,
        app.state,
        inputs.conversations,
        getattr(app.state, "runner_router", None),
        failure_message="Could not start session %s on a wake",
    )


def factory_input_saved(store: ConversationStore, session_id: str, input_id: str) -> bool:
    """Recognize saved input only after its destination becomes ineligible."""
    return store.get_item(session_id, input_id) is not None or store.factory_delivery_saved(
        session_id, input_id
    )


async def deliver_turn_result(
    app: Any,
    inputs: ManagedStartupInputs,
    conv: Conversation,
    text: str,
    *,
    user_id: str | None,
    stable_id: str,
    automatic: str | None = None,
    label_keys: tuple[str, ...] | None = None,
    delivery_claim: DeliveryClaim | None = None,
    factory_delivery: bool = False,
) -> Literal["delivering", "saved", False] | None:
    """Save *text* as the session's next user turn and start delivering it.

    A turn can also be saved for another live replica while Factory and host
    sharding are enabled. A retry with the same *stable_id*, 32 lowercase hex
    characters, finds the saved turn instead of adding another.

    :returns: The accepted state, False to drop, or None to retry later.
    """
    factory_delivery = factory_delivery and _feature_enabled(app, Feature.FACTORY_DIGEST_WRITES)
    candidate = NewConversationItem(
        type="message",
        response_id=PENDING_INPUT_RESPONSE_ID,
        created_by=user_id,
        data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
    )
    local = inputs.drains_here(app, conv)
    held = False
    if not local:
        if conv.archived or conv.agent_id is None:
            return False

        def load_saved_input() -> ConversationItem | None:
            saved = inputs.conversations.get_item(conv.id, stable_id)
            if saved is not None and factory_delivery and not delivery_matches(saved, candidate):
                raise FactoryDeliveryCollision()
            return saved

        saved = await asyncio.to_thread(load_saved_input)
        if saved is not None and saved.response_id != PENDING_INPUT_RESPONSE_ID:
            return "saved"
        flags = getattr(app.state, "feature_flags", None)
        host_store = getattr(app.state, "host_store", None)
        sharded = getattr(app.state, "host_sharded", False)
        if sharded and not (flags is not None and factory_may_be_enabled(flags)):
            # Another replica may hold the host and this one can't tell: retry, as before.
            return None
        remote = False
        # Only a sharded deployment has other replicas that could hold the turn's host or runner.
        if sharded:
            if conv.host_id and inputs.hosts.get(conv.host_id) is None and host_store is not None:
                remote = await asyncio.to_thread(host_store.is_online, conv.host_id)
            if not remote and conv.runner_id:
                liveness = await asyncio.to_thread(
                    inputs.conversations.get_runner_liveness, conv.id
                )
                remote = (
                    liveness is not None
                    and liveness[0] == conv.runner_id
                    and runner_seen_is_fresh(liveness[1])
                )
        if not remote:
            if saved is not None and conv.host_id is not None:
                # A held duplicate still needs its sleeping host to wake.
                _wake_held_turn(app, inputs, conv)
                return None
            if factory_delivery and (
                saved is not None
                or await asyncio.to_thread(
                    inputs.conversations.factory_delivery_saved,
                    conv.id,
                    stable_id,
                    candidate=candidate,
                )
            ):
                return "saved"
            if conv.host_id is None:
                return None
            held = True
    event = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "stable_id": stable_id,
            "content": [{"type": "input_text", "text": text}],
        },
    )
    try:
        factory_delivery = factory_delivery and _feature_enabled(
            app, Feature.FACTORY_DIGEST_WRITES
        )
        await inputs.enqueue(
            conv.id,
            event,
            user_id=user_id,
            headers=Headers(),
            first=False,
            automatic=automatic,
            user_authored=False,
            # A held turn isn't delivered yet, so its caller's claim stays retryable.
            delivery_claim=(
                replace(delivery_claim, complete=False)
                if held and delivery_claim is not None
                else delivery_claim
            ),
            factory_delivery=factory_delivery,
        )
    except FactoryDeliveryCollision:
        raise
    except FactoryDeliveryDeferred as exc:
        _logger.warning("Factory delivery deferred: %s", exc)
        raise
    except OmnigentError as exc:
        if exc.code != ErrorCode.CONFLICT:
            raise
        if factory_delivery:
            _logger.warning("Factory delivery deferred: %s", exc)
            return None
        # Legacy callers retry by id, including after their text or author changed.
        if await asyncio.to_thread(inputs.conversations.get_item, conv.id, stable_id) is None:
            return None
    if held:
        # Pending until the saved turn is delivered: the retry returns "delivering" then.
        _wake_held_turn(app, inputs, conv)
        return None
    if not local:
        return "saved"
    started = await inputs.deliver_pending(
        app, conv.id, conv if label_keys is not None else None, label_keys=label_keys
    )
    return "delivering" if started else "saved"


class ManagedStartupInputs:
    """Recover pending conversation items on the replica connected to their host."""

    def __init__(
        self,
        conversations: ConversationStore,
        hosts: HostRegistry,
        *,
        app: Any | None = None,
        feature_app: Any | None = None,
    ) -> None:
        self.conversations = conversations
        self.hosts = hosts
        # The app-bound startup service settles Stop immediately; ordinary turns await receipts.
        self._app = app
        self._feature_app = app if app is not None else feature_app
        _services.add(self)
        self.dispatch: StartupDispatch | None = None
        self._workers: dict[
            tuple[int, str], tuple[HostConnection, asyncio.Task[None], asyncio.Event]
        ] = {}
        self._runner_workers: dict[tuple[int, str], tuple[Any, asyncio.Task[None]]] = {}
        self._deliveries: dict[tuple[int, str], asyncio.Task[Any]] = {}
        self._receipt_watches: dict[tuple[int, str, str], asyncio.Task[None]] = {}
        # When each submitted input still awaiting its echo was sent, for its hold.
        self._sent_at: dict[tuple[int, str, str], float] = {}
        # Sessions without a managed host, each drained by its own task while it has inputs.
        self._drains: dict[tuple[int, str], tuple[asyncio.Task[None], asyncio.Event]] = {}
        #: The session access the server's projects confer. Saved inputs are delivered
        #: with it, as requests are, since their senders may be projects' members.
        self.session_access: ProjectSessionAccess | None = None
        # Sessions whose capped input waited on a continuation's closure: when to try
        # again and the current back-off, doubling up to a minute.
        self._closed_retries: dict[tuple[int, str], tuple[float, float]] = {}
        self._catch_up_refusals: dict[tuple[int, str], str | None] = {}
        self._factory_idle: OrderedDict[tuple[int, str], str] = OrderedDict()
        self._factory_idle_loop: asyncio.AbstractEventLoop | None = None
        self._factory_idle_task: asyncio.Task[None] | None = None
        self._factory_idle_unsubscribe: Callable[[], None] = lambda: None

    def start_factory_idle_drain(self, app: Any) -> None:
        """Join gated turn ends without starting a task or timer until a session idles."""
        from omnigent.factory.runtime import SessionTurnEnd

        runtime = app.state.factory
        if runtime is None:
            return
        self._factory_idle_loop = asyncio.get_running_loop()

        def remember(event: SessionTurnEnd) -> None:
            if self._factory_idle_loop is not None:
                self._factory_idle_loop.call_soon_threadsafe(
                    self.remember_factory_idle, app, event.conversation
                )

        self._factory_idle_unsubscribe = runtime.on_turn_end(
            remember, enabled=lambda: True, eligible=runtime.background_enabled
        )

    def remember_factory_idle(self, app: Any, conversation: Conversation) -> None:
        """Remember an already gated Factory session, also for future role keep-alives.

        Keep the newest 1,000 entries per pod; evicted sessions rejoin at their next turn end.
        """
        if self._factory_idle_loop is None:
            return
        if not app.state.factory.background_enabled() or not self.drains_here(app, conversation):
            return
        if conversation.runner_id is None:
            return
        key = (current_workspace_id(), conversation.id)
        self._factory_idle[key] = conversation.runner_id
        self._factory_idle.move_to_end(key)
        if len(self._factory_idle) > 1000:
            self._factory_idle.popitem(last=False)
        if self._factory_idle_task is None or self._factory_idle_task.done():
            with account_authority_scope(None, None):
                self._factory_idle_task = asyncio.create_task(
                    self._serve_factory_idle(app), name="factory-idle-inputs"
                )

    async def drain_factory_idle_once(self, app: Any) -> None:
        """Read one bounded pending-input index batch per workspace, then reuse delivery."""
        from omnigent.server.routes._sessions.common import _session_status_cache

        if not app.state.factory.background_enabled():
            self._factory_idle.clear()
            if self._factory_idle_task is not None:
                self._factory_idle_task.cancel()
                self._factory_idle_task = None
            return
        workspaces: dict[int, list[str]] = {}
        for key, runner_id in list(self._factory_idle.items()):
            with workspace_scope(key[0]):
                if not app.state.tunnel_registry.get(runner_id):
                    self._factory_idle.pop(key, None)
                elif _session_status_cache.get(key[1]) not in ("running", "waiting"):
                    workspaces.setdefault(key[0], []).append(key[1])
        for workspace_id, session_ids in workspaces.items():
            with workspace_scope(workspace_id):
                for offset in range(0, len(session_ids), 200):
                    if not app.state.factory.background_enabled():
                        self._factory_idle.clear()
                        return
                    pending = await asyncio.to_thread(
                        self.conversations.sessions_with_pending_inputs,
                        session_ids[offset : offset + 200],
                    )
                    for session_id in pending:
                        if (workspace_id, session_id) in self._factory_idle:
                            if not await self.deliver_pending(app, session_id):
                                self._factory_idle.pop((workspace_id, session_id), None)

    def _forget_factory_idle(self, key: tuple[int, str]) -> None:
        self._factory_idle.pop(key, None)
        if not self._factory_idle and self._factory_idle_task is not None:
            self._factory_idle_task.cancel()
            self._factory_idle_task = None

    async def _serve_factory_idle(self, app: Any) -> None:
        while self._factory_idle:
            await asyncio.sleep(15)
            try:
                await self.drain_factory_idle_once(app)
            except Exception:
                _logger.exception("Unable to drain idle Factory sessions")

    async def enqueue(
        self,
        session_id: str,
        event: SessionEventInput,
        *,
        user_id: str | None,
        headers: Headers,
        first: bool = True,
        automatic: str | None = None,
        user_authored: bool = False,
        factory_level_cap: int | None = None,
        factory_source_session_id: str | None = None,
        delivery_claim: DeliveryClaim | None = None,
        factory_delivery: bool = False,
    ) -> ConversationItem:
        """Save *event* as the session's next input, to be delivered in order.

        :param automatic: What sends an input nobody typed, e.g. ``"ticket_update"``.
            Allowlisted automatic kinds are counted into a catch-up note;
            other kinds fail visibly.
        """
        from omnigent.server.background_session_titles import background_session_titles_enabled
        from omnigent.server.routes._sessions.helpers import (
            _build_new_item,
            _stable_id_reuse_is_exact_retry,
        )

        try:
            SessionStartupInput.model_validate(event.model_dump())
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        raw_id = event.data.get("stable_id")
        input_id = (
            initial_input_id(session_id)
            if first
            else (
                raw_id
                if isinstance(raw_id, str) and re.fullmatch(r"[0-9a-f]{32}", raw_id)
                else uuid4().hex
            )
        )
        if event.type == "slash_command":
            event = event.model_copy(
                update={"data": {"agent": "pending", "arguments": "", **event.data}}
            )
        item = _build_new_item(event, PENDING_INPUT_RESPONSE_ID, created_by=user_id).model_copy(
            update={"stable_id": input_id, "status": "in_progress"}
        )
        item.data = item.data.model_copy(
            update={
                "startup_options": StartupInputOptions(
                    model_override=event.model_override,
                    tools=event.tools,
                    background_titles_enabled=background_session_titles_enabled(headers),
                    scheduled_run=current_scheduled_run(),
                    automatic=automatic,
                    user_authored=user_authored
                    and not (
                        factory_delivery
                        or headers.get(ORCHESTRATION_SOURCE_HEADER)
                        or headers.get(RUNNER_TUNNEL_TOKEN_HEADER)
                        or event.workflow_run_id is not None
                    ),
                    factory_level_cap=factory_level_cap,
                    factory_source_session_id=factory_source_session_id,
                    factory_delivery=factory_delivery,
                )
            }
        )
        append = partial(
            self.conversations.append,
            session_id,
            [item],
            **({"label_change": LabelChange(STARTUP_LABEL, lambda _: "pending")} if first else {}),
            **({"delivery_claim": delivery_claim} if delivery_claim is not None else {}),
        )
        if factory_level_cap is None:
            saved = await to_thread_joined(append)
        else:
            from omnigent.server.factory_turn_cap import write_with_input_cap

            saved = await write_with_input_cap(
                self.conversations,
                session_id,
                input_id,
                factory_level_cap,
                append,
            )
        if saved[0].deduplicated:
            if factory_delivery:
                return saved[0]
            if not _stable_id_reuse_is_exact_retry(saved[0], item):
                raise OmnigentError(
                    "This input id already belongs to a different message",
                    code=ErrorCode.CONFLICT,
                )
        if not first:
            conv = await asyncio.to_thread(
                self.conversations.get_conversation,
                session_id,
                label_keys=(STARTUP_LABEL, STARTUP_SETTLED_BY_LABEL),
            )
            settled = _settled_startup(conv) if conv is not None else None
            if settled is not None:
                # Settled after this was admitted, possibly after the settlement
                # failed what it saw: settle this input the same way.
                if await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    saved[0].id,
                    expected="in_progress",
                    status="failed",
                    created_at=saved[0].created_at,
                ):
                    withdrawn = settled == STARTUP_WITHDRAWN
                    await self._report_failure(
                        session_id,
                        "launch_withdrawn" if withdrawn else "launch_failed",
                        _WITHDRAWN_INPUT_NOTE if withdrawn else _FAILED_INPUT_NOTE,
                        publish_status=False,
                    )
            elif conv is not None and conv.labels.get(STARTUP_LABEL) == "cancelled":
                await self._repair_stopped(conv, self._app)
            elif conv is not None and STARTUP_LABEL not in conv.labels:
                # The startup finished as this was saved; keep later messages behind it.
                await asyncio.to_thread(
                    self.conversations.set_labels, session_id, {STARTUP_LABEL: "ready"}
                )
        return saved[0]

    async def record_launch_failure(
        self,
        session_id: str,
        reason: str | Callable[[], Awaitable[str]],
        *,
        move_claim: str | None = None,
    ) -> str:
        """
        Mark a failed launch on the session, for replicas without its tracker.

        No sandbox is left to deliver the saved inputs, so they are failed and
        the transcript says why. A deferred reason is resolved only after queued
        inputs are failed, so diagnostic I/O cannot race their delivery. Returns
        the resolved reason for callers recording the same failure elsewhere.

        :param move_claim: The claim of the move whose launch failed, which it
            still holds, or ``None`` for a create's launch.
        """

        def failure_details(message: str) -> dict[str, str]:
            return {
                STARTUP_FAILURE_SETTLED_BY_LABEL: move_claim or "",
                **{
                    key: message[index * LABEL_VALUE_MAX_LEN : (index + 1) * LABEL_VALUE_MAX_LEN]
                    for index, key in enumerate(STARTUP_FAILURE_LABEL_KEYS)
                },
            }

        labels = {STARTUP_LABEL: "failed"}
        if move_claim is not None:
            labels[STARTUP_SETTLED_BY_LABEL] = move_claim
        if isinstance(reason, str):
            labels.update(failure_details(reason))
        try:
            undelivered = await to_thread_joined(
                self.conversations.settle_launch_failure, session_id, labels
            )
        except (ConversationNotFoundError, StartupAttemptSuperseded):
            # Leave the new attempt's queued inputs alone.
            return await reason() if callable(reason) else reason
        if callable(reason):
            # Only deferred diagnostics can arrive after another attempt has started.
            reason = await reason()
            with contextlib.suppress(ConversationNotFoundError):
                await to_thread_joined(
                    self.conversations.set_labels, session_id, failure_details(reason)
                )
        claim = move_claim or ""
        if undelivered and await self._launch_still_failed(session_id, claim):
            await await_joined(
                self._report_failure(
                    session_id,
                    "launch_failed",
                    f"The message could not be delivered: {reason[:1000]}",
                    startup_failure_claim=claim,
                )
            )
        return reason

    async def _launch_still_failed(self, session_id: str, claim: str) -> bool:
        labels = await asyncio.to_thread(
            self.conversations.get_labels, session_id, (STARTUP_LABEL, STARTUP_SETTLED_BY_LABEL)
        )
        return (
            labels.get(STARTUP_LABEL) == "failed"
            and labels.get(STARTUP_SETTLED_BY_LABEL, "") == claim
        )

    async def release_held_inputs(
        self, session_id: str, message: str, *, move_claim: str | None
    ) -> None:
        """
        Settle a startup whose launch won't happen, without failing the session.

        The session keeps running where it is (its old host, or one that took
        it before the sandbox was ready). Messages held for the sandbox were
        never sent: they are failed with *message* so the user can send them
        again. A pending startup becomes :data:`STARTUP_WITHDRAWN` first, so
        later messages reach that host and one admitted meanwhile settles itself.
        A create withdrawn after a failed attach keeps that failure.

        :param session_id: The session the launch was for.
        :param message: Transcript note for the held messages, e.g. why they
            weren't sent.
        :param move_claim: The claim of the move whose launch this was, or
            ``None`` for a create's launch.
        """
        with contextlib.suppress(ConversationNotFoundError):
            if move_claim is None:
                # A late create must not overwrite another replica's failed attach.
                await asyncio.to_thread(
                    self.conversations.replace_label_if,
                    session_id,
                    STARTUP_LABEL,
                    expected="pending",
                    value=STARTUP_WITHDRAWN,
                )
            else:
                await asyncio.to_thread(
                    self.conversations.set_labels,
                    session_id,
                    {STARTUP_LABEL: STARTUP_WITHDRAWN, STARTUP_SETTLED_BY_LABEL: move_claim},
                )
        undelivered = False
        for item in await asyncio.to_thread(self.conversations.list_pending_inputs, session_id):
            if item.status == "in_progress":
                undelivered |= await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    item.id,
                    expected="in_progress",
                    status="failed",
                    created_at=item.created_at,
                )
        if undelivered:
            await self._report_failure(
                session_id, "launch_withdrawn", message, publish_status=False
            )

    async def drop_unclaimed(
        self,
        session_id: str,
        dropped: Callable[[ConversationItem], bool],
        *,
        note_id: str,
        note: Callable[[int], str],
    ) -> int:
        """Discard the session's unclaimed saved inputs that *dropped* picks.

        One pass over one page of the queue, which holds at most ``MAX_PENDING_INPUTS``.
        Each input still waiting is removed by a compare-and-set from that state, so an
        input a claim has taken is never touched. A failed input is left too: its claim
        may have sent it before its receipt timed out. A removed input's cap entry goes
        after it. A single transcript note, *note* of the count, says what was dropped,
        even when a later step of the pass fails or the pass is cancelled.

        :param note_id: Names the note, so a repeated pass doesn't add another.
        :returns: How many inputs were dropped.
        """
        from omnigent.server.factory_turn_cap import finish_input

        count = 0

        async def drop(item: ConversationItem) -> None:
            nonlocal count
            if not await asyncio.to_thread(
                self.conversations.transition_pending_input,
                session_id,
                item.id,
                expected="in_progress",
                status=None,
                created_at=item.created_at,
            ):
                return
            count += 1
            options = (
                item.data.startup_options
                if isinstance(item.data, (MessageData, SlashCommandData))
                else None
            )
            if options is not None and options.factory_level_cap is not None:
                try:
                    await asyncio.to_thread(finish_input, self.conversations, session_id, item.id)
                except Exception:
                    # The entry stays, so the session stays capped until /clear or a
                    # restart of the Lead removes it.
                    _logger.exception(
                        "Could not release the cap of dropped input %s in session %s",
                        item.id,
                        session_id,
                    )

        try:
            items, _ = await asyncio.to_thread(
                self.conversations.list_pending_inputs_page, session_id, limit=MAX_PENDING_INPUTS
            )
            for item in items:
                if item.status == "in_progress" and dropped(item):
                    # Joined, so a cancellation lets a removal commit, be counted and
                    # release its cap before it passes on.
                    await await_joined(drop(item))
        finally:
            if count:
                await await_joined(
                    self._report_failure(session_id, note_id, note(count), publish_status=False)
                )
        return count

    async def accepts(self, conv: Conversation, app: Any, client_holds: bool = False) -> bool:
        """Whether a new message must wait behind the session's startup."""
        from omnigent.server.managed_hosts import is_move_claim

        if is_move_claim(conv.runner_id):
            # A move onto a new sandbox holds the session from its claim until
            # the sandbox's runner replaces it: hold the message for the sandbox,
            # on any replica. A move that gives up settles what it held, then
            # releases the claim.
            return True
        state = conv.labels.get(STARTUP_LABEL)
        if state == "cancelled":
            await self._repair_stopped(conv, app)
        if state not in ("pending", "ready"):
            return False
        tracker = getattr(app.state, "managed_launches", None)
        launch = tracker.get(conv.id) if tracker is not None else None
        if launch is not None and launch.error is not None:
            # A newer remote startup can queue sends. Clients holding their own
            # message use the rendezvous to recheck the conflicting outcome.
            return (
                state == "pending"
                and conv.host_id is None
                and conv.runner_id is None
                and not launch.owns_startup_failure(conv)
                and not client_holds
            )
        if await self.has_undelivered(conv.id):
            return True
        if state != "pending":
            return False
        # Nothing is saved yet: hold the message only while the launch can
        # still deliver it. A bound host that is gone needs the message path's
        # relaunch instead.
        if launch is not None or conv.host_id is None:
            return True
        host_store = getattr(app.state, "host_store", None)
        host = (
            await asyncio.to_thread(host_store.get_host, conv.host_id)
            if host_store is not None
            else None
        )
        return host is not None and host_is_live(host)

    async def has_undelivered(self, session_id: str) -> bool:
        """Whether a saved input is still to be delivered (or confirmed) here."""
        return any(
            item.status in ("in_progress", "incomplete")
            for item in await asyncio.to_thread(self.conversations.list_pending_inputs, session_id)
        )

    async def snapshot(self, session_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """
        Render the session's saved inputs for its snapshot.

        :param session_id: Session/conversation identifier.
        :returns: ``(queued, failed)``, each a list of
            ``{"pending_id", "content", "created_by"?, "origin"?}`` in submission order.
            ``failed`` holds inputs no launch or delivery could hand over, so
            clients can show them as undelivered instead of dropping them.
            Each also carries ``preceding_item_ids`` and ``following_item_ids``,
            the transcript items saved just before it (newest first) and just
            after it (oldest first), so clients show it where it was sent.
        """
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        if conv is None:
            return [], []
        saved_message_delivery = self._app is not None and _feature_enabled(
            self._app, Feature.SAVED_MESSAGE_DELIVERY
        )
        queued: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for item in await asyncio.to_thread(self.conversations.list_pending_inputs, session_id):
            if (
                not saved_message_delivery
                and conv.labels.get(STARTUP_LABEL) == "cancelled"
                and item.status == "incomplete"
            ):
                continue
            entry = {
                "pending_id": pending_inputs.make_pending_id(session_id, item.id),
                "content": input_content(item),
                **({"created_by": item.created_by} if item.created_by else {}),
            }
            if isinstance(item.data, MessageData) and item.data.origin is not None:
                entry["origin"] = item.data.origin
            if item.status != "failed":
                queued.append(entry)
                continue
            neighbors = await asyncio.to_thread(self._neighbor_item_ids, session_id, item.id)
            if neighbors is not None:
                preceding, following = neighbors
                failed.append(
                    {**entry, "preceding_item_ids": preceding, "following_item_ids": following}
                )
        return queued, failed

    def _neighbor_item_ids(
        self, session_id: str, item_id: str
    ) -> tuple[list[str], list[str]] | None:
        """The ids of the items saved just before and after an input, or None once it is gone."""
        try:
            preceding = self.conversations.list_items(
                session_id, limit=_NEIGHBOR_ITEM_LIMIT, after=item_id, order="desc"
            )
            following = self.conversations.list_items(
                session_id, limit=_NEIGHBOR_ITEM_LIMIT, after=item_id, order="asc"
            )
        except StaleCursorError:
            return None
        return [item.id for item in preceding.data], [item.id for item in following.data]

    def host_changed(self, app: Any, host_id: str) -> None:
        if not _feature_enabled(app, Feature.HOST_SAVED_INPUT_SCAN):
            return
        key = (current_workspace_id(), host_id)
        connection = self.hosts.get(host_id)
        existing = self._workers.get(key)
        if existing is not None:
            previous, worker, wake = existing
            if connection is previous and not worker.done():
                wake.set()
                return
            worker.cancel()
        if connection is None or not connection.registered_with_managed_token:
            return
        wake = asyncio.Event()

        async def serve() -> None:
            after = None
            idle_delay = 0.25
            scan_busy = False
            retried_failed_page = False
            while self.hosts.get(host_id) is connection:
                if not _feature_enabled(app, Feature.HOST_SAVED_INPUT_SCAN):
                    return
                try:
                    housekeeping_enabled = _feature_enabled(app, Feature.SAVED_MESSAGE_DELIVERY)
                    # One read per page of the host's sessions; it returns only those whose
                    # recovery may do anything, so the rest are never read one by one.
                    ids, next_after = await asyncio.to_thread(
                        self.conversations.list_host_startup_work_page, host_id, after=after
                    )
                    for session_id in ids:
                        if self.hosts.get(host_id) is not connection:
                            return
                        scan_busy |= await self._recover_session(
                            app, session_id, connection, housekeeping_enabled=housekeeping_enabled
                        )
                    after = next_after
                    if after is None:
                        retried_failed_page = False
                except Exception:
                    _logger.exception("Unable to recover startup messages on host %s", host_id)
                    # A scan that failed past its first page left sessions unscanned: retry it
                    # soon, but only once, so a page that keeps failing backs off as usual.
                    if after is not None and not retried_failed_page:
                        scan_busy = True
                        retried_failed_page = True
                    after = None
                if after is None:
                    # Full pages alone must not reset the backoff for an idle host.
                    idle_delay = 0.25 if scan_busy else min(idle_delay * 2, 30.0)
                    scan_busy = False
                woken = False
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        wake.wait(), timeout=0.25 if after is not None else idle_delay
                    )
                    woken = True
                wake.clear()
                if woken and after is not None:
                    # The wake may be for a session on a page this scan already passed.
                    scan_busy = True

        task = asyncio.create_task(serve(), name=f"startup-inputs-{host_id}")
        self._workers[key] = (connection, task, wake)

        def remove_worker(done: asyncio.Task[None]) -> None:
            if self._workers.get(key, (None, None, None))[1] is done:
                self._workers.pop(key, None)

        task.add_done_callback(remove_worker)

    def runner_changed(self, app: Any, runner_id: str) -> None:
        """Recover saved turns in one paged pass for this runner connection."""
        key = (current_workspace_id(), runner_id)
        tunnels = app.state.tunnel_registry
        connection = tunnels.get(runner_id)
        existing = self._runner_workers.get(key)
        if not _feature_enabled(app, Feature.SAVED_MESSAGE_DELIVERY):
            if existing is not None:
                existing[1].cancel()
            return
        if existing is not None:
            if existing[0] is connection and not existing[1].done():
                return
            existing[1].cancel()
        if connection is None:
            return

        def runner_is_live() -> bool:
            return tunnels.get(runner_id) is connection and _feature_enabled(
                app, Feature.SAVED_MESSAGE_DELIVERY
            )

        async def serve() -> None:
            await asyncio.sleep(random.uniform(0, 1))
            after = None
            attempts = 0
            while runner_is_live():
                try:
                    page = await asyncio.to_thread(
                        self.conversations.list_runner_session_statuses,
                        runner_id,
                        limit=32,
                        after=after,
                    )
                    if not page:
                        return
                    if not runner_is_live():
                        return
                    ids = [session_id for session_id, _status in page]
                    conversations = await asyncio.to_thread(
                        self.conversations.get_conversations,
                        ids,
                        label_keys=(STARTUP_LABEL, EXPIRED_AUTOMATIC_LABEL),
                    )
                    if len(conversations) < len(ids):
                        _logger.warning(
                            "Saved-input recovery hydrated %d of %d sessions on runner %s",
                            len(conversations),
                            len(ids),
                            runner_id,
                        )
                    pending = set(
                        await asyncio.to_thread(
                            self.conversations.sessions_with_pending_inputs,
                            ids,
                        )
                    )
                    failed_sessions: list[Conversation] = []
                    for conv in conversations.values():
                        if not runner_is_live():
                            return
                        if not self.drains_here(app, conv):
                            continue
                        try:
                            await self._deliver_recovered_session(app, conv, pending)
                        except Exception:
                            # One unreadable session must not end the page for the others.
                            _logger.exception(
                                "Unable to recover saved inputs for session %s on runner %s",
                                conv.id,
                                runner_id,
                            )
                            failed_sessions.append(conv)
                    if failed_sessions:
                        # A transient read fault gets one more try after the rest of the page.
                        await asyncio.sleep(5)
                        if not runner_is_live():
                            return
                        # A failed read may come after a catch-up note committed, so re-read these.
                        failed_ids = [conv.id for conv in failed_sessions]
                        pending = set(
                            await asyncio.to_thread(
                                self.conversations.sessions_with_pending_inputs, failed_ids
                            )
                        )
                        fresh_conversations = await asyncio.to_thread(
                            self.conversations.get_conversations,
                            failed_ids,
                            label_keys=(STARTUP_LABEL, EXPIRED_AUTOMATIC_LABEL),
                        )
                        for failed_id in failed_ids:
                            if not runner_is_live():
                                return
                            conv = fresh_conversations.get(failed_id)
                            if conv is None:
                                continue
                            try:
                                await self._deliver_recovered_session(app, conv, pending)
                            except Exception:
                                _logger.exception(
                                    "Unable to recover saved inputs for session %s on runner %s",
                                    conv.id,
                                    runner_id,
                                )
                    attempts = 0
                    if len(page) < 32:
                        return
                    after = page[-1][0]
                except Exception:
                    _logger.exception("Unable to recover saved inputs on runner %s", runner_id)
                    attempts += 1
                    if attempts >= 3:
                        _logger.warning(
                            "Giving up saved-input recovery for runner %s after cursor %s",
                            runner_id,
                            after,
                        )
                        return
                    await asyncio.sleep(5 * attempts)
                    continue
                await asyncio.sleep(0.25)

        task = asyncio.create_task(serve(), name=f"runner-inputs-{runner_id}")
        self._runner_workers[key] = (connection, task)

        def remove_worker(done: asyncio.Task[None]) -> None:
            if self._runner_workers.get(key, (None, None))[1] is done:
                self._runner_workers.pop(key, None)

        task.add_done_callback(remove_worker)

    async def _deliver_recovered_session(
        self, app: Any, conv: Conversation, pending: set[str]
    ) -> None:
        """Deliver one recovered session's saved inputs, or catch up its expiry labels."""
        if conv.id in pending:
            await restore_pending_inputs(self.conversations, conv.id)
            await self.deliver_pending(app, conv.id, conv)
        elif parse_automatic_expiry(conv.labels.get(EXPIRED_AUTOMATIC_LABEL)).count:
            if await self._catch_up(app, conv.id):
                await self.deliver_pending(app, conv.id, conv)

    def drains_here(self, app: Any, conv: Conversation) -> bool:
        """Whether this server can deliver *conv*'s saved inputs now: it holds the tunnel
        of the session's host, or else of its runner."""
        if conv.archived or conv.agent_id is None:
            return False
        if conv.host_id is not None:
            # A host that restarted doesn't relaunch an idle session's runner. Delivery
            # goes through the session's event route, which relaunches it like a message.
            if self.hosts.get(conv.host_id) is not None:
                return True
        tunnels = getattr(app.state, "tunnel_registry", None)
        return (
            conv.runner_id is not None
            and tunnels is not None
            and bool(tunnels.get(conv.runner_id))
        )

    async def deliver_pending(
        self,
        app: Any,
        session_id: str,
        conv: Conversation | None = None,
        *,
        label_keys: tuple[str, ...] | None = None,
    ) -> bool:
        """Start delivering the session's saved inputs, in order; whether it started.

        A managed host's worker delivers its sessions' inputs; any other session the
        server can reach gets a task that delivers them until none are left. Inputs a
        server can't deliver stay saved.

        :param conv: The session, when the caller has just read it.
        """
        key = (current_workspace_id(), session_id)
        if (drain := self._drains.get(key)) is not None:
            drain[1].set()
            return True
        if conv is None:
            conv = await asyncio.to_thread(
                self.conversations.get_conversation, session_id, label_keys=label_keys
            )
        if conv is None:
            return False
        if conv.host_id is not None:
            connection = self.hosts.get(conv.host_id)
            if connection is None or connection.registered_with_managed_token:
                # This also retires the worker of a host that went away.
                self.host_changed(app, conv.host_id)
                if connection is not None:
                    return not conv.archived
        if not self.drains_here(app, conv):
            return False
        wake = asyncio.Event()
        # The send time is only written and read with saved-message delivery on.
        drain_label_keys = (STARTUP_LABEL,)
        if _feature_enabled(app, Feature.SAVED_MESSAGE_DELIVERY):
            drain_label_keys = (STARTUP_LABEL, SENT_AT_LABEL)
        task = asyncio.create_task(
            self._drain(
                app,
                key,
                wake,
                label_keys=drain_label_keys if label_keys is not None else None,
            ),
            name=f"session-inputs-{session_id}",
        )
        self._drains[key] = (task, wake)
        return True

    async def _drain(
        self,
        app: Any,
        key: tuple[int, str],
        wake: asyncio.Event,
        *,
        label_keys: tuple[str, ...] | None = None,
    ) -> None:
        session_id = key[1]
        task = asyncio.current_task()
        assert task is not None
        attempts = 0
        input_id: str | None = None
        try:
            while True:
                wake.clear()
                delay: float | None = None
                hold_end: float | None = None
                base_seconds = 0.25
                try:
                    conv = await asyncio.to_thread(
                        self.conversations.get_conversation, session_id, label_keys=label_keys
                    )
                    if conv is None or not self.drains_here(app, conv):
                        return
                    if conv.labels.get(STARTUP_LABEL) != "cancelled":
                        await self._housekeeping(app, session_id)
                    items = await asyncio.to_thread(
                        self.conversations.list_pending_inputs, session_id
                    )
                    if conv.labels.get(STARTUP_LABEL) == "cancelled":
                        interrupted = [item for item in items if item.status == "incomplete"]
                        if interrupted:
                            for item in interrupted:
                                self._watch_receipt(session_id, item.id)
                            with contextlib.suppress(TimeoutError):
                                await asyncio.wait_for(
                                    wake.wait(),
                                    timeout=5.0,
                                )
                            continue
                        await self._finish(session_id)
                    if all(item.status == "failed" for item in items):
                        await self._finish(session_id)
                        # Stay registered so shutdown can join this task. An input
                        # saved after the last read wakes it for another pass.
                        if not await self.has_undelivered(session_id) and not wake.is_set():
                            return
                        continue
                    deliver, hold_end = self._next_input(app, session_id, conv, items)
                    if deliver is not None and deliver.id != input_id:
                        input_id = deliver.id
                        # Released past an unconfirmed input, the backoff keeps climbing.
                        if not any(
                            item.status == "incomplete" for item in items[: items.index(deliver)]
                        ):
                            attempts = 0
                    if deliver is not None and (wait := self._closed_retry_wait(key)):
                        delay = wait
                    elif deliver is not None and key not in self._deliveries:
                        await self._deliver(
                            app, session_id, deliver, label_keys=label_keys, waiting_inputs=items
                        )
                        delay = self._closed_retry_wait(key) or None
                        # The next input may go out when this submission's hold ends.
                        if _feature_enabled(
                            app, Feature.SAVED_MESSAGE_DELIVERY
                        ) and _saved_input_waits_behind(items, items.index(deliver)):
                            hold_end = self._hold_end(app, conv, deliver)
                    else:
                        # Held back by a submitted input awaiting its receipt, or being delivered.
                        base_seconds = 0.5
                except Exception:
                    _logger.exception("Unable to deliver saved inputs for session %s", session_id)
                    base_seconds = 5.0
                attempts += 1
                if delay is None:
                    delay = retry_delay(attempts, base_seconds=base_seconds, max_seconds=30.0)
                if hold_end is not None:
                    delay = min(delay, max(0.0, hold_end - time.time()))
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), timeout=delay)
        finally:
            if self._drains.get(key, (None, None))[1] is wake:
                self._drains.pop(key, None)

    async def _recover_session(
        self,
        app: Any,
        session_id: str,
        connection: HostConnection,
        *,
        housekeeping_enabled: bool | None = None,
    ) -> bool:
        """Advance one session's startup here; return whether work is in flight."""
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        if conv is None or conv.host_id != connection.host_id:
            return False
        from omnigent.server.managed_hosts import is_move_claim, move_claim_is_live

        if is_move_claim(conv.runner_id):
            # A move holds the session until its sandbox's runner replaces the
            # claim or the claim is handed over to this replica: nothing to deliver
            # or finish yet, and soon a runner to start.
            return move_claim_is_live(conv.runner_id)
        state = conv.labels.get(STARTUP_LABEL)
        if state == "failed":
            return False
        if state == "cancelled":
            try:
                if await self._repair_stopped(conv, app):
                    return False
            except Exception:
                _logger.exception("Unable to repair stopped inputs for session %s", session_id)
                return False
        if state != "cancelled":
            await self._housekeeping(app, session_id, enabled=housekeeping_enabled)
        items = await asyncio.to_thread(self.conversations.list_pending_inputs, session_id)
        if state == "cancelled":
            interrupted = [item for item in items if item.status == "incomplete"]
            if interrupted:
                for item in interrupted:
                    self._watch_receipt(session_id, item.id)
                return False
            await self._finish(session_id)
        # A refused input waits for an explicit retry without holding back the
        # ones behind it. One submitted to a native harness and awaiting its
        # transcript receipt still does: it may already have run.
        head = next((item for item in items if item.status != "failed"), None)
        if head is not None:
            # Delivered even without the label: a message saved while the label
            # was being cleared still belongs to this session's startup.
            key = (current_workspace_id(), session_id)
            if head.status == "in_progress" and self._closed_retry_wait(key):
                # A continuation closed the queue; its back-off decides the next try.
                return False
            if head.status == "in_progress" and key not in self._deliveries:
                task = asyncio.create_task(
                    self._deliver(app, session_id, head, waiting_inputs=items),
                    name=f"startup-input-{session_id}",
                )
                self._deliveries[key] = task
            elif head.status == "incomplete":
                self._watch_receipt(session_id, head.id)
            return head.status == "in_progress"
        if state == "pending" and conv.runner_id is None:
            # The launch bound this host on a replica without its tunnel, so it
            # could not start the runner; start it here.
            from omnigent.server.routes.sessions import _launch_runner_on_host

            attempt = await _launch_runner_on_host(
                conv, self.conversations, self.hosts, connection
            )
            if attempt.error or attempt.error_code:
                reason = attempt.error or attempt.error_code or "the host refused the launch"
                await self._report_failure(
                    session_id,
                    f"launch_{attempt.runner_id}",
                    f"The agent could not start on the sandbox: {reason[:1000]}",
                )
            return True
        if state is not None and not items:
            # A runner is bound and nothing is left to deliver.
            await self._finish(session_id)
        return False

    async def _finish(self, session_id: str) -> None:
        """Clear a drained session's startup state so later reads skip it."""
        await to_thread_joined(self.conversations.settle_pending_inputs, session_id)

    async def _deliver(
        self,
        app: Any,
        session_id: str,
        item: ConversationItem,
        *,
        label_keys: tuple[str, ...] | None = None,
        waiting_inputs: Sequence[ConversationItem] = (),
    ) -> None:
        options = (
            item.data.startup_options
            if isinstance(item.data, (MessageData, SlashCommandData))
            else None
        )
        projects = (
            project_session_access_scope(self.session_access)
            if self.session_access is not None
            else contextlib.nullcontext()
        )
        with (
            projects,
            scheduled_run_scope(options.scheduled_run if options else None, session_id=session_id),
        ):
            start_fire_stage("input_validation", session_id=session_id)
            await self._deliver_scoped(
                app, session_id, item, label_keys=label_keys, waiting_inputs=waiting_inputs
            )

    async def _deliver_scoped(
        self,
        app: Any,
        session_id: str,
        item: ConversationItem,
        *,
        label_keys: tuple[str, ...] | None = None,
        waiting_inputs: Sequence[ConversationItem] = (),
    ) -> None:
        if self.dispatch is None:
            return
        key = (current_workspace_id(), session_id)
        task = asyncio.current_task()
        assert task is not None
        if key in self._deliveries and self._deliveries[key] is not task:
            return
        self._deliveries[key] = task
        context: StartupInputContext | None = None
        sent = False
        dispatch_id = uuid4().hex
        try:
            conv = await asyncio.to_thread(
                self.conversations.get_conversation,
                session_id,
                label_keys=None if label_keys is None else (*label_keys, *_MANAGER_LABELS),
            )
            current = await asyncio.to_thread(self.conversations.get_item, session_id, item.id)
            if (
                conv is None
                or conv.labels.get(STARTUP_LABEL) == "cancelled"
                or current is None
                or current.response_id != PENDING_INPUT_RESPONSE_ID
                or current.status != "in_progress"
            ):
                return
            options = (
                item.data.startup_options
                if isinstance(item.data, (MessageData, SlashCommandData))
                else None
            )
            context = StartupInputContext(
                app,
                Headers(
                    {
                        "x-omnigent-background-session-titles": "on"
                        if options and options.background_titles_enabled
                        else "off",
                    }
                ),
                item.created_by,
                item.id,
                factory_level_cap=options.factory_level_cap if options else None,
                input_created_at=item.created_at,
                waiting_inputs=waiting_inputs,
                factory_source_session_id=options.factory_source_session_id if options else None,
                user_authored=bool(
                    options
                    and options.user_authored
                    and not (
                        options.factory_delivery or options.automatic or options.scheduled_run
                    )
                ),
            )
            event = SessionEventInput(
                type=item.type,
                data={**item.data.model_dump(exclude={"startup_options"}), "stable_id": item.id},
                model_override=options.model_override if options else None,
                tools=options.tools if options else None,
            )
            log_delivery(
                "scheduled_run_prompt_dispatch_started",
                session_id=session_id,
                input_id=item.id,
                dispatch_id=dispatch_id,
            )
            if await asyncio.to_thread(_unlinked_manager_input, app, conv):
                # Unlink removed this Slack manager while its sandbox started: never send it.
                await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    item.id,
                    expected="in_progress",
                    status="failed",
                    created_at=item.created_at,
                )
                return
            response = await self.dispatch(context, session_id, event)
            if response.get("denied"):
                raise ValueError(str(response.get("reason", "Input denied by policy")))
            if context.submitted:
                sent = True
                log_prompt_sent(session_id, input_id=item.id, dispatch_id=dispatch_id)
                start_fire_stage("post_delivery", session_id=session_id)
                if (
                    item.id == initial_input_id(session_id)
                    and conv.labels.get(MANAGER_TARGET_LABEL)
                    and factory_may_be_enabled(app.state.feature_flags)
                ):
                    from omnigent.factory.slack_manager_fire import clear_manager_initializing

                    tasks = getattr(app.state, "scheduled_task_store", None)
                    if tasks is not None:
                        try:
                            watcher = await asyncio.to_thread(
                                tasks.get, conv.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY)
                            )
                            if watcher is not None and watcher.session_id == session_id:
                                await clear_manager_initializing(app.state, watcher)
                        except Exception:
                            _logger.exception(
                                "Unable to clear manager initializing marker for session %s",
                                session_id,
                            )
                if not response.get("pending_id") and not response.get("item_id"):
                    # Native overlays such as /btw have no transcript echo.
                    from omnigent.server.routes.sessions import (
                        _build_new_item,
                        _publish_input_consumed,
                    )

                    receipt = _build_new_item(
                        event, "startup_command", created_by=item.created_by
                    ).model_copy(update={"stable_id": item.id, "replaces_pending_id": item.id})
                    [saved] = await asyncio.to_thread(
                        self.conversations.append, session_id, [receipt]
                    )
                    _publish_input_consumed(
                        session_id,
                        saved,
                        cleared_pending_id=pending_inputs.make_pending_id(session_id, item.id),
                    )
                elif pending_id := response.get("pending_id"):
                    sent_at = time.time()
                    self._sent_at[(current_workspace_id(), session_id, item.id)] = sent_at
                    self._watch_receipt(session_id, item.id, str(pending_id))
                    # Only with saved-message delivery: the flag-off path must add no write.
                    if _feature_enabled(app, Feature.SAVED_MESSAGE_DELIVERY):
                        try:
                            await asyncio.to_thread(
                                self.conversations.set_labels,
                                session_id,
                                {SENT_AT_LABEL: f"{item.id}:{sent_at}"},
                            )
                        except Exception:
                            # The receipt watch and hold already run from memory.
                            _logger.warning(
                                "Unable to record the send time for session %s",
                                session_id,
                                exc_info=True,
                            )
                # A Stop committed during delivery must remain cancelled.
                await asyncio.to_thread(
                    self.conversations.replace_label_if,
                    session_id,
                    STARTUP_LABEL,
                    expected=conv.labels.get(STARTUP_LABEL),
                    value="ready",
                )
        except asyncio.CancelledError:
            log_delivery(
                "scheduled_run_prompt_dispatch_interrupted",
                session_id=session_id,
                failure_stage=current_fire_stage(),
                input_id=item.id,
                dispatch_id=dispatch_id,
                outcome="sent"
                if sent
                else "uncertain"
                if context and context.submitted
                else "not_sent",
            )
            raise
        except Exception as exc:
            if await self._waits_out_session_move(session_id, exc):
                return
            log_delivery(
                "scheduled_run_stage_failed",
                session_id=session_id,
                input_id=item.id,
                failure_stage="post_delivery" if sent else current_fire_stage(),
                dispatch_id=dispatch_id,
                outcome="sent"
                if sent
                else "uncertain"
                if context and context.submitted
                else "not_sent",
                exception_type=type(exc).__name__,
            )
            _logger.exception("Unable to deliver saved message for session %s", session_id)
            if (context is None or not context.submitted) and automatic_kind(
                item, session_id
            ) in EXPIRABLE_AUTOMATIC_KINDS:
                try:
                    await self._expire_automatic(app, session_id, item)
                    return
                except Exception:
                    _logger.exception(
                        "Unable to record automatic expiry for session %s", session_id
                    )
            if context is None or not context.submitted:
                await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    item.id,
                    expected="in_progress",
                    status="failed",
                    created_at=item.created_at,
                )
            uncertain = bool(context and context.submitted)
            await self._report_failure(
                session_id,
                item.id,
                (
                    "Delivery could not be confirmed, so later messages wait behind it. "
                    "Check the terminal; if the agent never got it, press Stop, which "
                    "also clears the waiting messages, then send them again. "
                    if uncertain
                    else "The message is saved but could not be delivered. "
                )
                + str(exc)[:1000],
            )
        finally:
            self._deliveries.pop(key, None)
            if context is not None and context.deferred:
                _, previous = self._closed_retries.get(key, (0.0, 0.0))
                backoff = min(max(previous * 2, 1.0), 60.0)
                self._closed_retries[key] = (time.monotonic() + backoff, backoff)
            else:
                self._closed_retries.pop(key, None)

    def _closed_retry_wait(self, key: tuple[int, str]) -> float:
        """Seconds before a session whose queue a continuation closed is tried again."""
        retry = self._closed_retries.get(key)
        return 0.0 if retry is None else max(retry[0] - time.monotonic(), 0.0)

    async def _housekeeping(
        self, app: Any, session_id: str, *, probe_count: bool = False, enabled: bool | None = None
    ) -> bool:
        if enabled is None:
            enabled = _feature_enabled(app, Feature.SAVED_MESSAGE_DELIVERY)
        if not enabled:
            return False
        try:
            if (
                probe_count
                and not parse_automatic_expiry(
                    await asyncio.to_thread(self.conversations.get_automatic_expiry, session_id)
                ).count
            ):
                return False
            await self._catch_up(app, session_id)
            return True
        except Exception:
            _logger.exception("Unable to prepare catch-up for session %s", session_id)
            return False

    async def _expire_automatic(self, app: Any, session_id: str, item: ConversationItem) -> bool:
        """Count an allowlisted input only after winning its pre-submission drop."""
        if automatic_kind(item, session_id) not in EXPIRABLE_AUTOMATIC_KINDS:
            return False
        counting = _feature_enabled(app, Feature.SAVED_MESSAGE_DELIVERY)
        # A failed count rolls the drop back and raises, so the input stays pending.
        dropped = await asyncio.to_thread(
            self.conversations.transition_pending_input,
            session_id,
            item.id,
            expected="in_progress",
            status=None,
            expired_since=item.created_at if counting else None,
            created_at=item.created_at,
        )
        if dropped:
            pending_inputs.resolve(session_id, pending_inputs.make_pending_id(session_id, item.id))
        return dropped

    async def _catch_up(self, app: Any, session_id: str) -> bool:
        """Return whether this call saved a note and reset its count atomically."""
        from omnigent.server.routes._auth_helpers import get_session_owner_id

        key = (current_workspace_id(), session_id)
        while True:
            conv = await asyncio.to_thread(
                self.conversations.get_conversation,
                session_id,
                label_keys=(STARTUP_LABEL, STARTUP_SETTLED_BY_LABEL),
            )
            if conv is None or conv.archived or _settled_startup(conv) is not None:
                self._catch_up_refusals.pop(key, None)
                return False
            raw = await asyncio.to_thread(self.conversations.get_automatic_expiry, session_id)
            if raw is None:
                self._catch_up_refusals.pop(key, None)
                return False
            ledger = parse_automatic_expiry(raw)
            if not ledger.count:
                self._catch_up_refusals.pop(key, None)
                return False
            if ledger.previous:
                previous = await asyncio.to_thread(
                    self.conversations.get_item, session_id, ledger.previous
                )
                if (
                    previous is not None
                    and previous.response_id == PENDING_INPUT_RESPONSE_ID
                    and previous.status != "failed"
                ):
                    return False
            input_id = uuid5(NAMESPACE_URL, f"catch-up:{session_id}:{ledger.trigger}").hex
            text = catch_up_message(
                since=ledger.since,
                count=ledger.count,
                now=ledger.at,
                on_board=conv.project_id is not None,
            )
            user_id = await asyncio.to_thread(
                get_session_owner_id, session_id, getattr(app.state, "permission_store", None)
            )
            try:
                with scheduled_run_scope(None):
                    await self.enqueue(
                        session_id,
                        SessionEventInput(
                            type="message",
                            data={
                                "role": "user",
                                "stable_id": input_id,
                                "content": [{"type": "input_text", "text": f"[System: {text}]"}],
                            },
                        ),
                        user_id=user_id,
                        headers=Headers(),
                        first=False,
                        user_authored=False,
                        delivery_claim=DeliveryClaim(
                            session_id, EXPIRED_AUTOMATIC_LABEL, raw, input_id
                        ),
                    )
            except OmnigentError as exc:
                if exc.code == ErrorCode.CONFLICT:
                    current = await asyncio.to_thread(
                        self.conversations.get_automatic_expiry, session_id
                    )
                    if (
                        current == input_id
                        or await asyncio.to_thread(
                            self.conversations.get_item, session_id, input_id
                        )
                        is not None
                    ):
                        self._catch_up_refusals.pop(key, None)
                        return False
                    if current != raw:
                        continue
                if (
                    key not in self._catch_up_refusals
                    or self._catch_up_refusals[key] != ledger.previous
                ):
                    _logger.warning(
                        "Admission refused catch-up for session %s: %s", session_id, exc
                    )
                    self._catch_up_refusals[key] = ledger.previous
                return False
            self._catch_up_refusals.pop(key, None)
            return True

    async def _waits_out_session_move(self, session_id: str, exc: Exception) -> bool:
        """Whether *exc* refused delivery only while ``/clear`` moves the session.

        The input stays queued; the host worker delivers it once the move
        ends, as after any other transient wait.
        """
        from omnigent.server.routes._sessions.orchestration import _session_is_moving

        if not (
            isinstance(exc, OmnigentError)
            and exc.code == ErrorCode.CONFLICT
            and _session_is_moving(session_id)
        ):
            return False
        _logger.info("Saved message for session %s waits for /clear to finish", session_id)
        return True

    def _watch_receipt(self, session_id: str, item_id: str, pending_id: str | None = None) -> None:
        """Arm one receipt deadline for a fresh or recovered submission, without replaying it."""
        key = (current_workspace_id(), session_id, item_id)
        if key in self._receipt_watches:
            return
        pending_id = (
            pending_id
            or (
                pending_inputs.pending_id_for_stable_id(
                    session_id, item_id, include_interrupted=False
                )
                if self._feature_app is not None
                and _feature_enabled(self._feature_app, Feature.SAVED_MESSAGE_DELIVERY)
                else None
            )
            or pending_inputs.pending_id_for_stable_id(session_id, item_id)
            or pending_inputs.make_pending_id(session_id, item_id)
        )
        watch = asyncio.create_task(
            self._expire_unconfirmed(session_id, item_id, pending_id),
            name=f"startup-input-receipt-{session_id}",
        )
        self._receipt_watches[key] = watch

        def forget(_done: asyncio.Task[None]) -> None:
            if self._receipt_watches.get(key) is _done:
                self._receipt_watches.pop(key, None)
                self._sent_at.pop(key, None)

        watch.add_done_callback(forget)

    def _next_input(
        self, app: Any, session_id: str, conv: Conversation, items: list[ConversationItem]
    ) -> tuple[ConversationItem | None, float | None]:
        """
        The saved input to deliver now, else when the submitted one holding the rest ends.

        Inputs go out strictly in saved order, so a restart rebuilds receipts in the order
        they were sent. A submitted input awaiting its echo holds back the inputs behind it
        until its hold ends, after which they go out while its receipt watch carries on.
        """
        for position, item in enumerate(items):
            if item.status == "failed":
                continue
            if item.status == "incomplete":
                self._watch_receipt(session_id, item.id)
                # Without saved-message delivery, nothing goes out past an unconfirmed input.
                if not _feature_enabled(app, Feature.SAVED_MESSAGE_DELIVERY):
                    return None, None
                hold_end = self._hold_end(app, conv, item)
                # With nothing queued behind it, the hold has nothing to release.
                if hold_end is not None and _saved_input_waits_behind(items, position):
                    return None, hold_end
                continue
            return item, None
        return None, None

    def _hold_end(self, app: Any, conv: Conversation, item: ConversationItem) -> float | None:
        """When a submitted input awaiting its echo stops holding back the inputs behind it."""
        sent_at = self._sent_at.get((current_workspace_id(), conv.id, item.id))
        if sent_at is None and _feature_enabled(app, Feature.SAVED_MESSAGE_DELIVERY):
            # After a restart only the input last sent has its send time recorded.
            recorded_id, _, raw_time = (conv.labels.get(SENT_AT_LABEL) or "").partition(":")
            if recorded_id == item.id:
                sent_at = _persisted_send_time(raw_time)
        if sent_at is None or time.time() - sent_at >= _RECEIPT_HOLD_S:
            return None
        return sent_at + _RECEIPT_HOLD_S

    async def _expire_unconfirmed(self, session_id: str, item_id: str, pending_id: str) -> None:
        """Fail a submitted input whose transcript echo never came, freeing the ones behind it."""
        await asyncio.sleep(_RECEIPT_TIMEOUT_S)
        while (
            held_ago := pending_inputs.seconds_since_delivery_held(session_id, pending_id)
        ) is not None and held_ago < _RECEIPT_TIMEOUT_S:
            await asyncio.sleep(_RECEIPT_TIMEOUT_S - held_ago)
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        if conv is None:
            return
        saved_message_delivery = self._app is not None and _feature_enabled(
            self._app, Feature.SAVED_MESSAGE_DELIVERY
        )
        cancelled_turn = (
            not saved_message_delivery and conv.labels.get(STARTUP_LABEL) == "cancelled"
        )
        transition_pending_input = self.conversations.transition_pending_input
        if saved_message_delivery:
            transition_pending_input = partial(
                transition_pending_input, label_change=LabelChange(STARTUP_LABEL, _unless_stopped)
            )
        # The echo replaces the row, so only an input still awaiting it changes here.
        try:
            if not await asyncio.to_thread(
                transition_pending_input,
                session_id,
                item_id,
                expected="incomplete",
                status=None if cancelled_turn else "failed",
            ):
                return
        except _StartupStopped:
            item = await asyncio.to_thread(self.conversations.get_item, session_id, item_id)
            if item is not None:
                await self._settle_stopped(session_id, [item])
        else:
            # Its queued bubble now renders from the failed row instead.
            pending_inputs.resolve(session_id, pending_id)
            if not cancelled_turn:
                await self._report_failure(
                    session_id,
                    f"unconfirmed_{item_id}",
                    _UNCONFIRMED_INPUT_NOTE,
                    publish_status=False,
                )
        if conv.host_id is not None:
            wake_startup_worker(conv.host_id)
        if (drain := self._drains.get((current_workspace_id(), session_id))) is not None:
            drain[1].set()

    async def retry(self, session_id: str) -> PendingInputRetryResult:
        changed = False
        waiting = False
        for item in await asyncio.to_thread(self.conversations.list_pending_inputs, session_id):
            waiting |= item.status in ("in_progress", "incomplete")
            if item.status == "failed":
                if await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    item.id,
                    expected="failed",
                    status="in_progress",
                    created_at=item.created_at,
                ):
                    changed = True
                    if self._feature_app is not None and _feature_enabled(
                        self._feature_app, Feature.SAVED_MESSAGE_DELIVERY
                    ):
                        pending_inputs.resolve(
                            session_id, pending_inputs.make_pending_id(session_id, item.id)
                        )
        return PendingInputRetryResult(changed=changed, waiting=waiting or changed)

    async def cancel(self, session_id: str) -> None:
        saved_message_delivery = self._app is not None and _feature_enabled(
            self._app, Feature.SAVED_MESSAGE_DELIVERY
        )
        items = await asyncio.to_thread(self.conversations.list_pending_inputs, session_id)
        # Skip an idle queue. Settlement rechecks the state under lock before
        # changing any inputs, even if a failure committed after this read.
        if not items or all(item.status == "failed" for item in items):
            labels = await asyncio.to_thread(
                self.conversations.get_labels, session_id, (STARTUP_LABEL,)
            )
            state = labels.get(STARTUP_LABEL)
            if state == "failed" or (not items and state != "pending"):
                return
        key = (current_workspace_id(), session_id)
        interrupted = await to_thread_joined(
            self.conversations.settle_pending_inputs,
            session_id,
            cancel=True,
            **({"preserve_failed": True} if saved_message_delivery else {}),
        )
        task = self._deliveries.get(key)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if interrupted and saved_message_delivery:
            try:
                await self._close_stopped(session_id, submitted=interrupted)
            except Exception:
                _logger.exception("Unable to settle stopped inputs for session %s", session_id)
        else:
            for item_id in interrupted:
                pending_inputs.mark_interrupted(
                    session_id, [pending_inputs.make_pending_id(session_id, item_id)]
                )
                self._watch_receipt(session_id, item_id)
        if (drain := self._drains.get(key)) is not None:
            drain[1].set()

    async def _repair_stopped(self, conv: Conversation, app: Any | None) -> bool:
        """Repair an older stopped queue only at recovery or a new input."""
        if (
            app is None
            or not _feature_enabled(app, Feature.SAVED_MESSAGE_DELIVERY)
            or conv.labels.get(STARTUP_LABEL) != "cancelled"
        ):
            return False
        connection = self.hosts.get(conv.host_id) if conv.host_id is not None else None
        if self._app is None and (
            connection is None or not connection.registered_with_managed_token
        ):
            return False
        if connection is None or connection.registered_with_managed_token:
            await self._close_stopped(conv.id)
        return True

    async def _close_stopped(self, session_id: str, *, submitted: list[str] | None = None) -> None:
        """Settle a bounded stopped queue, preserving inputs saved after Stop."""
        items, after = await asyncio.to_thread(
            self.conversations.list_pending_inputs_page,
            session_id,
            limit=MAX_PENDING_INPUTS,
            index_ordered=True,
        )
        if after is not None:
            raise OmnigentError("Too many startup inputs to settle", code=ErrorCode.CONFLICT)
        if submitted is not None:
            items = [item for item in items if item.id in submitted]
        await self._settle_stopped(session_id, items)
        await to_thread_joined(
            self.conversations.settle_pending_inputs, session_id, only_if_cancelled=True
        )

    async def _settle_stopped(self, session_id: str, items: list[ConversationItem]) -> None:
        """Settle only submitted inputs retained by Stop's locked transaction."""
        # A fenced or failed settlement must leave every submission with a deadline.
        for item in items:
            if item.status == "incomplete":
                self._watch_receipt(session_id, item.id)

        def retain_receipt(item: ConversationItem, automatic: bool, state: str | None) -> str:
            state = _only_stopped(state)
            if not automatic:
                pending_ids = pending_inputs.pending_ids_for_stable_id(session_id, item.id)
                if not pending_ids:
                    pending_ids = [_record_pending_input(session_id, item)]
                pending_inputs.mark_interrupted(session_id, pending_ids)
            return state

        unconfirmed: str | None = None
        for item in items:
            # Stop deletes unsent rows; queued rows here may have arrived afterward.
            if item.status != "incomplete":
                continue
            automatic = automatic_kind(item, session_id) in EXPIRABLE_AUTOMATIC_KINDS
            counting = (
                automatic
                and self._app is not None
                and _feature_enabled(self._app, Feature.SAVED_MESSAGE_DELIVERY)
            )
            key = (current_workspace_id(), session_id, item.id)
            pending_id = pending_inputs.make_pending_id(session_id, item.id)
            receipt = pending_inputs.delivery_attributes_for(session_id, pending_id)
            sent_at = self._sent_at.get(key)
            # Detach without cancelling: a rolled-back settlement still needs this deadline.
            watch = self._receipt_watches.pop(key, None)
            transition = asyncio.create_task(
                asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    item.id,
                    expected="incomplete",
                    status=None if automatic else "failed",
                    created_at=item.created_at,
                    expired_since=item.created_at if counting else None,
                    label_change=LabelChange(
                        STARTUP_LABEL, partial(retain_receipt, item, automatic)
                    ),
                )
            )
            try:
                changed = await await_joined(transition)
            except _StartupResumed:
                break
            finally:
                committed = (
                    transition.done()
                    and not transition.cancelled()
                    and transition.exception() is None
                    and transition.result()
                )
                if committed:
                    if key not in self._receipt_watches and self._sent_at.get(key) == sent_at:
                        self._sent_at.pop(key, None)
                    if automatic:
                        attempt = receipt.get("delivery_attempt_id")
                        current = pending_inputs.delivery_attributes_for(session_id, pending_id)
                        if receipt and current.get("delivery_attempt_id") == attempt:
                            pending_inputs.resolve(
                                session_id,
                                pending_id,
                                delivery_attempt_id=attempt if isinstance(attempt, str) else None,
                            )
                    else:
                        unconfirmed = unconfirmed or item.id
                    if watch is not None and watch is not asyncio.current_task():
                        watch.cancel()
                elif watch is not None:
                    if not watch.done():
                        replacement = self._receipt_watches.setdefault(key, watch)
                        if replacement is not watch and watch is not asyncio.current_task():
                            watch.cancel()
                    elif key not in self._receipt_watches and self._sent_at.get(key) == sent_at:
                        self._sent_at.pop(key, None)
            if not changed:
                continue
            if watch is not None and watch is not asyncio.current_task():
                await asyncio.gather(watch, return_exceptions=True)
        if unconfirmed is not None:
            await self._report_failure(
                session_id, f"stopped_{unconfirmed}", _UNCONFIRMED_INPUT_NOTE, publish_status=False
            )

    async def _report_failure(
        self,
        session_id: str,
        failure_id: str,
        message: str,
        *,
        publish_status: bool = True,
        startup_failure_claim: str | None = None,
    ) -> None:
        """Record and broadcast a startup failure, and by default fail the session."""
        from omnigent.server.routes._sessions.common import _session_sandbox_status_cache
        from omnigent.server.routes.sessions import (
            _publish_external_conversation_item,
            _publish_sandbox_status,
            _publish_status,
        )

        previous_status = _session_sandbox_status_cache.get(session_id)
        if startup_failure_claim is None and (
            await asyncio.to_thread(self.conversations.get_conversation, session_id, label_keys=())
            is None
        ):
            return

        persisted = await asyncio.to_thread(
            self.conversations.append,
            session_id,
            [
                NewConversationItem(
                    type="error",
                    response_id=f"startup_{failure_id}",
                    stable_id=uuid5(
                        NAMESPACE_URL, f"startup-failure:{session_id}:{failure_id}"
                    ).hex,
                    data=ErrorData(
                        source="execution", code="startup_input_failed", message=message
                    ),
                )
            ],
            startup_failure_claim=startup_failure_claim,
        )
        if startup_failure_claim is not None:
            # The note was fenced under the append lock. A recovery can also
            # start after it commits, while the event loop awaits the result.
            if not persisted or not await self._launch_still_failed(
                session_id, startup_failure_claim
            ):
                return
            if _session_sandbox_status_cache.get(session_id) is not previous_status:
                return
        for item in persisted:
            if not item.deduplicated:
                _publish_external_conversation_item(session_id, item)
        if publish_status:
            _publish_sandbox_status(session_id, "failed", message)
            _publish_status(
                session_id,
                "failed",
                failure_origin="startup_input_failed",
                failure_detail=ErrorDetail(code="startup_input_failed", message=message),
            )

    async def shutdown(self) -> None:
        self._factory_idle_unsubscribe()
        self._factory_idle_loop = None
        self._factory_idle.clear()
        tasks = [
            *([self._factory_idle_task] if self._factory_idle_task is not None else []),
            *(task for _, task, _ in self._workers.values()),
            *(task for _, task in self._runner_workers.values()),
            *(task for task, _ in self._drains.values()),
            *self._deliveries.values(),
            *self._receipt_watches.values(),
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._workers.clear()
        self._runner_workers.clear()
        self._catch_up_refusals.clear()
