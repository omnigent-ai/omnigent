"""Accept startup messages into conversation history and recover them on the host's replica."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
import weakref
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from starlette.datastructures import Headers

from omnigent.db.db_models import current_workspace_id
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
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.runtime import pending_inputs
from omnigent.server import session_queue_stats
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
from omnigent.server.schemas import SessionEventInput, SessionStartupInput
from omnigent.stores.conversation_store import (
    PENDING_INPUT_RESPONSE_ID,
    STARTUP_LABEL,
    ConversationNotFoundError,
    ConversationStore,
)
from omnigent.stores.host_store import host_is_live

_logger = logging.getLogger(__name__)
# Terminal startup state of a launch withdrawn before it ran (a refused or
# superseded move). Nothing queues behind it, and an input admitted just before
# it was set settles itself when it sees it.
STARTUP_WITHDRAWN = "withdrawn"
# The move claim a startup was withdrawn or failed under. A move settles while
# it still holds the session, so a message held for it can be saved after; this
# tells that message the startup is settled, while a later move's claim, held
# before that move marks its own startup pending, isn't taken for it.
STARTUP_SETTLED_BY_LABEL = "omnigent.startup.settled_by"
_WITHDRAWN_INPUT_NOTE = (
    "The message wasn't sent: the sandbox launch it was waiting for was withdrawn. Send it again."
)
_FAILED_INPUT_NOTE = (
    "The message could not be delivered: the sandbox it was waiting for failed to launch."
)
# How long a submitted native input waits for its transcript echo before it stops
# holding back the messages behind it. The CLI can take a message without ever
# recording it (e.g. a slash command Claude Code answers only in its TUI), and then
# no echo comes. Matches the in-memory pending-input TTL.
_RECEIPT_TIMEOUT_S = 600.0
# How long a submitted native input whose echo hasn't come yet holds back the saved
# inputs behind it. After that they go out in order, and its receipt watch carries on:
# a late echo still settles it, and a missing one no longer delays everything else.
_RECEIPT_HOLD_S = 30.0
# Claude submits a prompt typed during a busy turn only at the next tool boundary
# or when the turn ends, so the timeout waits out a turn still running, up to this
# long after the send, then allows the echo a moment to arrive.
_RECEIPT_BUSY_CAP_S = 3600.0
_RECEIPT_BUSY_RECHECK_S = 15.0
_RECEIPT_IDLE_GRACE_S = 30.0
# "<item id>:<unix time>" of the input last submitted to a native harness, so the
# receipt timeout survives a server restart.
SENT_AT_LABEL = "omnigent.startup.sent"

AUTOMATIC_TTL_ENV = "OMNIGENT_AUTOMATIC_MESSAGE_TTL_SECONDS"
_DEFAULT_AUTOMATIC_TTL_S = 720.0
# "<oldest expired created_at>:<count>" while automatic turns expired unseen.
EXPIRED_AUTOMATIC_LABEL = "omnigent.expired_automatic"
CATCH_UP = "catch_up"


def _automatic_ttl_s() -> float:
    raw = os.environ.get(AUTOMATIC_TTL_ENV, "").strip()
    try:
        return max(0.0, float(raw)) if raw else _DEFAULT_AUTOMATIC_TTL_S
    except ValueError:
        return _DEFAULT_AUTOMATIC_TTL_S


def automatic_kind(item: ConversationItem, session_id: str) -> str | None:
    """
    What sent a saved input on its own, e.g. ``"ticket_update"``, or None.

    None for a person's message and for the input a session was created for,
    such as a scheduled run's prompt in its new session: those stay for retry.
    """
    if item.id == initial_input_id(session_id):
        return None
    options = (
        item.data.startup_options
        if isinstance(item.data, (MessageData, SlashCommandData))
        else None
    )
    if options is None:
        return None
    if options.automatic:
        return options.automatic
    return "scheduled_prompt" if options.scheduled_run is not None else None


def peer_sender(item: ConversationItem) -> str | None:
    """The session that sent a saved peer message, or None for anyone else's input."""
    options = item.data.startup_options if isinstance(item.data, MessageData) else None
    return options.from_session if options is not None else None


def _expired_ledger(conv: Conversation | None) -> tuple[int, int] | None:
    raw = conv.labels.get(EXPIRED_AUTOMATIC_LABEL) if conv is not None else None
    try:
        since, count = (int(part) for part in (raw or "").split(":"))
    except ValueError:
        return None
    return since, count


def catch_up_message(*, since: int, count: int, now: float, on_board: bool) -> str:
    """The one turn that replaces automatic messages this session never received."""
    minutes = max(1, round((now - since) / 60))
    started = time.strftime("%H:%M UTC", time.gmtime(since))
    plural = "" if count == 1 else "s"
    return (
        f"Catch-up: this session couldn't receive messages for about {minutes} minute"
        f"{'' if minutes == 1 else 's'} (since {started}), so {count} automatic update"
        f"{plural} (ticket digests, ticket updates or scheduled prompts) expired instead of "
        "being delivered. Messages people typed and messages from other sessions were kept. "
        + (
            f"Re-read the board for tickets that changed since {started} before acting."
            if on_board
            else "Check anything those updates would have covered before acting."
        )
    )


_UNCONFIRMED_INPUT_NOTE = (
    "The agent never confirmed it received this message. Check the terminal; "
    "if the agent didn't act on it, send it again."
)
# How many transcript items on each side of an undelivered input its snapshot names.
# Not every item renders, so clients place the message next to the nearest one they show.
_NEIGHBOR_ITEM_LIMIT = 20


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


def session_is_busy(conv: Conversation) -> bool:
    """Whether the session's agent is mid-turn, by this replica's status or the saved one."""
    from omnigent.server.routes._sessions.common import _session_status_cache

    return _session_status_cache.get(conv.id, conv.live_status) in ("running", "waiting")


async def late_native_receipt(
    store: ConversationStore, session_id: str, text: str
) -> ConversationItem | None:
    """
    The failed saved input a transcript mirror with no queued match belongs to.

    An input failed for want of its receipt may still be submitted later, e.g.
    after a turn that outlasted the timeout; its echo then settles it as delivered.

    :param text: The mirrored user message text.
    :returns: The oldest failed input whose text matches, or ``None``.
    """
    for item in await asyncio.to_thread(store.list_pending_inputs, session_id):
        if item.status == "failed" and pending_inputs.mirror_matches_content(
            text, input_content(item)
        ):
            return item
    return None


async def restore_pending_inputs(store: ConversationStore, session_id: str) -> None:
    """Restore native receipt matching after an AP restart, without submitting again."""
    for item in await asyncio.to_thread(store.list_pending_inputs, session_id):
        if (
            item.status == "incomplete"
            and pending_inputs.pending_id_for_stable_id(session_id, item.id) is None
        ):
            options = (
                item.data.startup_options
                if isinstance(item.data, (MessageData, SlashCommandData))
                else None
            )
            pending_id = pending_inputs.record(
                session_id,
                input_content(item),
                stable_id=item.id,
                created_by=item.created_by,
                origin=item.data.origin if isinstance(item.data, MessageData) else None,
                background_titles_enabled=bool(options and options.background_titles_enabled),
            )
            conv = await asyncio.to_thread(store.get_conversation, session_id)
            if conv is not None and conv.labels.get(STARTUP_LABEL) == "cancelled":
                pending_inputs.mark_interrupted(session_id, [pending_id])


@dataclass
class StartupInputContext:
    """The accepted sender's identity, independent of the browser's lifetime."""

    app: Any
    headers: Headers
    user_id: str | None
    input_id: str
    submitted: bool = False
    submitted_at: float | None = None

    async def is_disconnected(self) -> bool:
        return False

    async def claim(self, store: ConversationStore, session_id: str) -> bool:
        # Leave the row queued throughout launch, authorization and policy checks.
        # A submitted native input is never replayed without its transcript receipt.
        start_fire_stage("input_claim", session_id=session_id)
        self.submitted = await to_thread_joined(
            store.transition_pending_input,
            session_id,
            self.input_id,
            expected="in_progress",
            status="incomplete",
        )
        if self.submitted:
            self.submitted_at = time.time()
            start_fire_stage("prompt_send", session_id=session_id)
        return self.submitted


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


def session_inputs(app: Any) -> ManagedStartupInputs | None:
    """The queue for existing sessions, including deployments without managed launches."""
    return getattr(app.state, "session_inputs", None) or getattr(app.state, "startup_inputs", None)


async def deliver_turn(
    app: Any,
    inputs: ManagedStartupInputs,
    conv: Conversation,
    text: str,
    *,
    user_id: str | None,
    stable_id: str,
    automatic: str | None = None,
) -> bool | None:
    """Save *text* as the session's next user turn and start delivering it.

    Nothing is saved unless this server can deliver it now. A retry with the same
    *stable_id*, 32 lowercase hex characters, finds the turn saved before rather than
    adding another.

    :returns: Whether the turn will be delivered, or ``None`` to retry on its owning replica.
    """
    if not inputs.drains_here(app, conv):
        if conv.archived or conv.agent_id is None:
            return False
        saved = await asyncio.to_thread(inputs.conversations.get_item, conv.id, stable_id)
        if saved is not None and saved.response_id != PENDING_INPUT_RESPONSE_ID:
            return True
        return None
    event = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "stable_id": stable_id,
            "content": [{"type": "input_text", "text": text}],
        },
    )
    try:
        await inputs.enqueue(
            conv.id, event, user_id=user_id, headers=Headers(), first=False, automatic=automatic
        )
    except OmnigentError as exc:
        # The id names a turn saved by an earlier try, before its text changed.
        if exc.code != ErrorCode.CONFLICT:
            raise
    return True if await inputs.deliver_pending(app, conv.id) else None


class ManagedStartupInputs:
    """Recover pending conversation items on the replica connected to their host."""

    def __init__(
        self,
        conversations: ConversationStore,
        hosts: HostRegistry,
        *,
        include_external_hosts: bool = False,
    ) -> None:
        self.conversations = conversations
        self.hosts = hosts
        self.include_external_hosts = include_external_hosts
        _services.add(self)
        self.dispatch: StartupDispatch | None = None
        self._workers: dict[
            tuple[int, str], tuple[HostConnection, asyncio.Task[None], asyncio.Event]
        ] = {}
        self._runner_workers: dict[tuple[int, str], tuple[Any, asyncio.Task[None]]] = {}
        self._deliveries: dict[tuple[int, str], asyncio.Task[Any]] = {}
        self._receipt_watches: dict[tuple[int, str, str], asyncio.Task[None]] = {}
        # When each submitted input still awaiting its echo was sent, for the hold.
        self._sent_at: dict[tuple[int, str, str], float] = {}
        # Submitted inputs whose hold has ended: they no longer hold back the rest.
        self._released: set[tuple[int, str, str]] = set()
        # Sessions without a managed host, each drained by its own task while it has inputs.
        self._drains: dict[tuple[int, str], tuple[asyncio.Task[None], asyncio.Event]] = {}
        #: The session access the server's projects confer. Saved inputs are delivered
        #: with it, as requests are, since their senders may be projects' members.
        self.session_access: ProjectSessionAccess | None = None

    async def enqueue(
        self,
        session_id: str,
        event: SessionEventInput,
        *,
        user_id: str | None,
        headers: Headers,
        first: bool = True,
        automatic: str | None = None,
        from_session: str | None = None,
    ) -> ConversationItem:
        """Save *event* as the session's next input, to be delivered in order.

        :param automatic: What sends an input nobody typed, e.g. ``"ticket_update"``.
            Set it only when what the input says is kept elsewhere: such an input that
            can't be delivered is dropped quietly instead of shown as undelivered.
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
                    from_session=from_session,
                )
            }
        )
        # Joined, so a create undone after a cancellation deletes this input too.
        saved = await to_thread_joined(self.conversations.append, session_id, [item])
        if saved[0].deduplicated and not _stable_id_reuse_is_exact_retry(saved[0], item):
            raise OmnigentError(
                "This input id already belongs to a different message", code=ErrorCode.CONFLICT
            )
        kind = automatic_kind(saved[0], session_id)
        if kind is not None and not saved[0].deduplicated:
            # A person's or peer's arrival is counted where the send is checked.
            session_queue_stats.record(
                session_id, session_queue_stats.input_class(kind), "arrived"
            )
        if first:
            await to_thread_joined(
                self.conversations.set_labels, session_id, {STARTUP_LABEL: "pending"}
            )
        else:
            conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
            settled = _settled_startup(conv) if conv is not None else None
            if settled is not None:
                # Settled after this was admitted, possibly after the settlement
                # failed what it saw: settle this input the same way.
                if await self._fail_or_expire(session_id, saved[0], expected="in_progress"):
                    withdrawn = settled == STARTUP_WITHDRAWN
                    await self._report_failure(
                        session_id,
                        "launch_withdrawn" if withdrawn else "launch_failed",
                        _WITHDRAWN_INPUT_NOTE if withdrawn else _FAILED_INPUT_NOTE,
                        publish_status=False,
                    )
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
        undelivered = False
        labels = {STARTUP_LABEL: "failed"}
        if move_claim is not None:
            labels[STARTUP_SETTLED_BY_LABEL] = move_claim
        if await asyncio.to_thread(self.conversations.get_conversation, session_id) is not None:
            with contextlib.suppress(ConversationNotFoundError):
                await asyncio.to_thread(self.conversations.set_labels, session_id, labels)
            for item in await asyncio.to_thread(
                self.conversations.list_pending_inputs, session_id
            ):
                if item.status == "in_progress":
                    undelivered |= await self._fail_or_expire(
                        session_id, item, expected="in_progress"
                    )
        reason = await reason() if callable(reason) else reason
        if undelivered:
            await self._report_failure(
                session_id,
                "launch_failed",
                f"The message could not be delivered: {reason[:1000]}",
            )
        return reason

    async def release_held_inputs(
        self, session_id: str, message: str, *, move_claim: str | None
    ) -> None:
        """
        Settle a startup whose launch won't happen, without failing the session.

        The session keeps running where it is (its old host, or one that took
        it before the sandbox was ready). Messages held for the sandbox were
        never sent: they are failed with *message* so the user can send them
        again. The startup becomes :data:`STARTUP_WITHDRAWN` first, so later
        messages reach that host and one admitted meanwhile settles itself.

        :param session_id: The session the launch was for.
        :param message: Transcript note for the held messages, e.g. why they
            weren't sent.
        :param move_claim: The claim of the move whose launch this was, or
            ``None`` for a create's launch.
        """
        labels = {STARTUP_LABEL: STARTUP_WITHDRAWN}
        if move_claim is not None:
            labels[STARTUP_SETTLED_BY_LABEL] = move_claim
        with contextlib.suppress(ConversationNotFoundError):
            await asyncio.to_thread(self.conversations.set_labels, session_id, labels)
        undelivered = False
        for item in await asyncio.to_thread(self.conversations.list_pending_inputs, session_id):
            if item.status == "in_progress":
                undelivered |= await self._fail_or_expire(session_id, item, expected="in_progress")
        if undelivered:
            await self._report_failure(
                session_id, "launch_withdrawn", message, publish_status=False
            )

    async def accepts(self, conv: Conversation, app: Any) -> bool:
        """Whether a new message must wait behind the session's startup."""
        from omnigent.server.managed_hosts import is_move_claim

        if is_move_claim(conv.runner_id):
            # A move onto a new sandbox holds the session from its claim until
            # the sandbox's runner replaces it: hold the message for the sandbox,
            # on any replica. A move that gives up settles what it held, then
            # releases the claim.
            return True
        state = conv.labels.get(STARTUP_LABEL)
        if state not in ("pending", "ready"):
            return False
        # A failed launch can't deliver anything; the message path reports why.
        # The tracker knows on the launching replica, the label everywhere.
        tracker = getattr(app.state, "managed_launches", None)
        launch = tracker.get(conv.id) if tracker is not None else None
        if launch is not None and launch.error is not None:
            return False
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

    async def snapshot(
        self, conv: Conversation
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[ConversationItem]]:
        """
        Render the session's saved inputs for its snapshot.

        :param conv: The session, as the caller just read it.
        :returns: ``(queued, failed, saved)``: the first two each a list of
            ``{"pending_id", "content", "created_by"?, "origin"?}`` in submission order.
            ``failed`` holds inputs no launch or delivery could hand over, so
            clients can show them as undelivered instead of dropping them.
            Each also carries ``preceding_item_ids`` and ``following_item_ids``,
            the transcript items saved just before it (newest first) and just
            after it (oldest first), so clients show it where it was sent.
            ``saved`` is the rows they came from.
        """
        session_id = conv.id
        cancelled = conv.labels.get(STARTUP_LABEL) == "cancelled"
        queued: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        rows = await asyncio.to_thread(self.conversations.list_pending_inputs, session_id)
        saved = [item for item in rows if not (cancelled and item.status == "incomplete")]
        for item in saved:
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
        return queued, failed, saved

    async def has_waiting_automatic(
        self,
        session_id: str,
        kind: str,
        *,
        other_than: str | None = None,
        sent_within_s: float = 0.0,
    ) -> bool:
        """
        Whether an automatic input of ``kind`` still waits for the session's agent.

        It waits while it is queued and not sent, or was sent within ``sent_within_s``
        and its echo hasn't come back. A sender whose content the board already holds
        can wait for it and then send one combined turn, instead of queueing another
        behind it; the window keeps a lost echo from holding that sender for long.

        :param other_than: An input id to leave out, e.g. the one the caller is about
            to re-send after a crash, which dedupes instead of queueing again.
        """
        items = await asyncio.to_thread(self.conversations.list_pending_inputs, session_id)
        now = time.time()
        for item in items:
            if item.id == other_than or automatic_kind(item, session_id) != kind:
                continue
            if item.status == "in_progress":
                return True
            if item.status == "incomplete" and sent_within_s > 0:
                sent_at = self._sent_at.get((current_workspace_id(), session_id, item.id))
                if sent_at is not None and now - sent_at < sent_within_s:
                    return True
        return False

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
        key = (current_workspace_id(), host_id)
        connection = self.hosts.get(host_id)
        existing = self._workers.get(key)
        if existing is not None:
            previous, worker, wake = existing
            if connection is previous and not worker.done():
                wake.set()
                return
            worker.cancel()
        if connection is None or (
            not connection.registered_with_managed_token and not self.include_external_hosts
        ):
            return
        wake = asyncio.Event()

        async def serve() -> None:
            after = None
            delay = 0.25
            while self.hosts.get(host_id) is connection:
                busy = False
                try:
                    ids = await asyncio.to_thread(
                        self.conversations.list_host_conversation_ids, host_id, after=after
                    )
                    for session_id in ids:
                        if self.hosts.get(host_id) is not connection:
                            return
                        busy |= await self._recover_session(app, session_id, connection)
                    after = ids[-1] if len(ids) == 32 else None
                    delay = 0.25 if busy or after else min(delay * 2, 30.0)
                except Exception:
                    _logger.exception("Unable to recover startup messages on host %s", host_id)
                    after = None
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), timeout=delay)
                wake.clear()

        task = asyncio.create_task(serve(), name=f"startup-inputs-{host_id}")
        self._workers[key] = (connection, task, wake)

        def remove_worker(done: asyncio.Task[None]) -> None:
            if self._workers.get(key, (None, None, None))[1] is done:
                self._workers.pop(key, None)

        task.add_done_callback(remove_worker)

    def runner_changed(self, app: Any, runner_id: str) -> None:
        """Recover saved turns in bounded pages while this replica owns the runner tunnel."""
        key = (current_workspace_id(), runner_id)
        tunnels = app.state.tunnel_registry
        connection = tunnels.get(runner_id)
        existing = self._runner_workers.get(key)
        if existing is not None:
            if existing[0] is connection and not existing[1].done():
                return
            existing[1].cancel()
        if connection is None:
            return

        async def serve() -> None:
            after = None
            idle_delay = 0.25
            scan_busy = False
            while tunnels.get(runner_id) is connection:
                try:
                    conversations = await asyncio.to_thread(
                        self.conversations.list_conversations_by_runner_id,
                        runner_id,
                        limit=32,
                        after=after,
                    )
                    for conv in conversations:
                        if tunnels.get(runner_id) is not connection:
                            return
                        if not self.drains_here(app, conv):
                            continue
                        await restore_pending_inputs(self.conversations, conv.id)
                        if await self.has_undelivered(conv.id):
                            scan_busy |= await self.deliver_pending(app, conv.id, conv)
                    after = conversations[-1].id if len(conversations) == 32 else None
                except Exception:
                    _logger.exception("Unable to recover saved inputs on runner %s", runner_id)
                    after = None
                if after is None:
                    # Full pages alone must not reset the backoff for an idle runner.
                    idle_delay = 0.25 if scan_busy else min(idle_delay * 2, 30.0)
                    scan_busy = False
                await asyncio.sleep(0.25 if after is not None else idle_delay)

        task = asyncio.create_task(serve(), name=f"runner-inputs-{runner_id}")
        self._runner_workers[key] = (connection, task)

        def remove_worker(done: asyncio.Task[None]) -> None:
            if self._runner_workers.get(key, (None, None))[1] is done:
                self._runner_workers.pop(key, None)

        task.add_done_callback(remove_worker)

    def drains_here(self, app: Any, conv: Conversation) -> bool:
        """Whether this server can deliver *conv*'s saved inputs now: it holds the tunnel
        of the session's managed host (any host with ``include_external_hosts``), or else
        of its runner."""
        if conv.archived or conv.agent_id is None:
            return False
        if conv.host_id is not None:
            connection = self.hosts.get(conv.host_id)
            if connection is not None and (
                connection.registered_with_managed_token or self.include_external_hosts
            ):
                return True
        tunnels = getattr(app.state, "tunnel_registry", None)
        return (
            conv.runner_id is not None
            and tunnels is not None
            and bool(tunnels.get(conv.runner_id))
        )

    async def deliver_pending(
        self, app: Any, session_id: str, conv: Conversation | None = None
    ) -> bool:
        """Start delivering the session's saved inputs, in order; whether it started.

        A managed host's worker (any host's, with ``include_external_hosts``) delivers
        its sessions' inputs; any other session the server can reach gets a task that
        delivers them until none are left. Inputs a server can't deliver stay saved.

        :param conv: The session, when the caller has just read it.
        """
        key = (current_workspace_id(), session_id)
        if (drain := self._drains.get(key)) is not None:
            drain[1].set()
            return True
        if conv is None:
            conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        if conv is None:
            return False
        if conv.host_id is not None:
            connection = self.hosts.get(conv.host_id)
            if (
                connection is None
                or connection.registered_with_managed_token
                or self.include_external_hosts
            ):
                # This also retires the worker of a host that went away.
                self.host_changed(app, conv.host_id)
                if connection is not None:
                    return not conv.archived
        if not self.drains_here(app, conv):
            return False
        wake = asyncio.Event()
        task = asyncio.create_task(
            self._drain(app, key, wake), name=f"session-inputs-{session_id}"
        )
        self._drains[key] = (task, wake)
        return True

    async def _drain(self, app: Any, key: tuple[int, str], wake: asyncio.Event) -> None:
        session_id = key[1]
        task = asyncio.current_task()
        assert task is not None
        delay = 0.25
        try:
            while True:
                wake.clear()
                try:
                    conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
                    if conv is None or not self.drains_here(app, conv):
                        return
                    items = await asyncio.to_thread(
                        self.conversations.list_pending_inputs, session_id
                    )
                    if conv.labels.get(STARTUP_LABEL) == "cancelled":
                        interrupted = [item for item in items if item.status == "incomplete"]
                        if interrupted:
                            for item in interrupted:
                                self._watch_receipt(conv, item)
                            with contextlib.suppress(TimeoutError):
                                await asyncio.wait_for(wake.wait(), timeout=0.25)
                            continue
                        await self._finish(session_id)
                    head = next((item for item in items if item.status != "failed"), None)
                    if head is None:
                        await self._finish(session_id)
                        # Stop taking wakes before the last look, so an input saved
                        # after it starts a new task instead of waking this one.
                        if self._drains.get(key, (None, None))[1] is wake:
                            self._drains.pop(key)
                        if key in self._drains or not await self.has_undelivered(session_id):
                            return
                        self._drains[key] = (task, wake)
                        continue
                    deliver, waiting = self._next_input(conv, items)
                    if deliver is not None and key not in self._deliveries:
                        await self._deliver(app, session_id, deliver)
                        delay = 0.25
                    else:
                        # Held back by one awaiting its receipt, or being delivered.
                        if waiting is not None:
                            self._watch_receipt(conv, waiting)
                        delay = min(delay * 2, 5.0)
                except Exception:
                    _logger.exception("Unable to deliver saved inputs for session %s", session_id)
                    delay = 5.0
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), timeout=delay)
        finally:
            if self._drains.get(key, (None, None))[1] is wake:
                self._drains.pop(key, None)

    async def _recover_session(
        self, app: Any, session_id: str, connection: HostConnection
    ) -> bool:
        """Advance one session's startup here; return whether work is in flight."""
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        if conv is None or conv.archived or conv.host_id != connection.host_id:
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
        items = await asyncio.to_thread(self.conversations.list_pending_inputs, session_id)
        if state == "cancelled":
            interrupted = [item for item in items if item.status == "incomplete"]
            if interrupted:
                for item in interrupted:
                    self._watch_receipt(conv, item)
                return False
            await self._finish(session_id)
        # A refused input waits for an explicit retry without holding back the
        # ones behind it. One submitted to a native harness and awaiting its
        # transcript receipt still does: it may already have run.
        if any(item.status != "failed" for item in items):
            # Delivered even without the label: a message saved while the label
            # was being cleared still belongs to this session's startup.
            key = (current_workspace_id(), session_id)
            deliver, waiting = self._next_input(conv, items)
            if deliver is not None and key not in self._deliveries:
                task = asyncio.create_task(
                    self._deliver(app, session_id, deliver), name=f"startup-input-{session_id}"
                )
                self._deliveries[key] = task
            elif waiting is not None:
                self._watch_receipt(conv, waiting)
            return deliver is not None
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

    async def _deliver(self, app: Any, session_id: str, item: ConversationItem) -> None:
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
            await self._deliver_scoped(app, session_id, item)

    async def _deliver_scoped(self, app: Any, session_id: str, item: ConversationItem) -> None:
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
        catch_up = False
        dispatch_id = uuid4().hex
        try:
            conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
            current = await asyncio.to_thread(self.conversations.get_item, session_id, item.id)
            if (
                conv is None
                or conv.labels.get(STARTUP_LABEL) == "cancelled"
                or current is None
                or current.response_id != PENDING_INPUT_RESPONSE_ID
                or current.status != "in_progress"
            ):
                return
            kind = automatic_kind(current, session_id)
            if kind not in (None, CATCH_UP) and time.time() - current.created_at > (
                _automatic_ttl_s()
            ):
                # Stale automatic turns are replaced by one catch-up note.
                catch_up = await self._expire_stale(session_id)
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
            response = await self.dispatch(context, session_id, event)
            if response.get("denied"):
                raise ValueError(str(response.get("reason", "Input denied by policy")))
            if context.submitted:
                sent = True
                session_queue_stats.record(
                    session_id,
                    session_queue_stats.input_class(automatic_kind(item, session_id)),
                    "taken",
                )
                log_prompt_sent(session_id, input_id=item.id, dispatch_id=dispatch_id)
                start_fire_stage("post_delivery", session_id=session_id)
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
                    self._start_receipt_watch(
                        session_id,
                        item.id,
                        str(pending_id),
                        _RECEIPT_TIMEOUT_S,
                        sent_at=context.submitted_at or time.time(),
                    )
                # A Stop committed during delivery must remain cancelled.
                await asyncio.to_thread(
                    self.conversations.replace_label_if,
                    session_id,
                    STARTUP_LABEL,
                    expected=conv.labels.get(STARTUP_LABEL),
                    value="ready",
                )
                await asyncio.to_thread(
                    self.conversations.set_labels,
                    session_id,
                    {SENT_AT_LABEL: f"{item.id}:{context.submitted_at or time.time()}"},
                )
                if kind == CATCH_UP:
                    await asyncio.to_thread(
                        self.conversations.delete_label, session_id, EXPIRED_AUTOMATIC_LABEL
                    )
                else:
                    catch_up = True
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
            ) is not None:
                # Nobody typed it: it expires quietly instead of showing as undelivered.
                await self._expire_automatic(session_id, item, expected="in_progress")
                return
            if context is None or not context.submitted:
                await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    item.id,
                    expected="in_progress",
                    status="failed",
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
            if catch_up:
                try:
                    await self._catch_up(app, session_id, item.created_by)
                except Exception:
                    _logger.exception("Unable to send a catch-up note to session %s", session_id)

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

    def _start_receipt_watch(
        self, session_id: str, item_id: str, pending_id: str, delay: float, *, sent_at: float
    ) -> None:
        key = (current_workspace_id(), session_id, item_id)
        existing = self._receipt_watches.get(key)
        if existing is not None and not existing.done():
            existing.cancel()
        self._sent_at[key] = sent_at
        watch = asyncio.create_task(
            self._expire_unconfirmed(
                session_id, item_id, pending_id, delay=delay, sent_at=sent_at
            ),
            name=f"startup-input-receipt-{session_id}",
        )
        self._receipt_watches[key] = watch

        def forget(done: asyncio.Task[None]) -> None:
            if self._receipt_watches.get(key) is done:
                self._receipt_watches.pop(key, None)
                self._sent_at.pop(key, None)
                self._released.discard(key)

        watch.add_done_callback(forget)

    def _next_input(
        self, conv: Conversation, items: list[ConversationItem]
    ) -> tuple[ConversationItem | None, ConversationItem | None]:
        """The saved input to deliver next, else the submitted one it waits on.

        Failed inputs wait for an explicit retry and hold nothing back. A submitted
        input awaiting its echo holds back the ones behind it for :data:`_RECEIPT_HOLD_S`;
        after that they go out in order while its receipt watch carries on.
        """
        session_queue_stats.record_queue_depth(
            conv.id, sum(1 for item in items if item.status != "failed")
        )
        first_automatic = None
        for item in items:
            if item.status == "failed":
                continue
            if item.status == "incomplete":
                if self._holds_back(conv, item):
                    return None, item
                self._watch_receipt(conv, item)
                continue
            # A person's or another session's message goes before automatic ones.
            if automatic_kind(item, conv.id) is None:
                return item, None
            if first_automatic is None:
                first_automatic = item
        return first_automatic, None

    def _holds_back(self, conv: Conversation, item: ConversationItem) -> bool:
        """Whether a submitted input awaiting its echo is still within its hold."""
        key = (current_workspace_id(), conv.id, item.id)
        if key in self._released:
            return False
        sent_at = self._sent_at.get(key)
        if sent_at is None:
            # After a restart, only the last input sent has a recorded send time.
            recorded_id, _, raw_time = (conv.labels.get(SENT_AT_LABEL) or "").partition(":")
            if recorded_id == item.id:
                with contextlib.suppress(ValueError):
                    sent_at = float(raw_time)
        return sent_at is not None and time.time() - sent_at < _RECEIPT_HOLD_S

    def _watch_receipt(self, conv: Conversation, item: ConversationItem) -> None:
        """
        Time out a submitted input found awaiting its echo with no watch here.

        After a restart the in-memory watch is gone; the timeout runs from the
        recorded send time, or from now when none was recorded.
        """
        key = (current_workspace_id(), conv.id, item.id)
        if key in self._receipt_watches:
            return
        now = time.time()
        sent_at = now
        recorded_id, _, raw_time = (conv.labels.get(SENT_AT_LABEL) or "").partition(":")
        if recorded_id == item.id:
            with contextlib.suppress(ValueError):
                sent_at = min(now, float(raw_time))
        _logger.info(
            "Saved input %s for session %s awaits its receipt; timing out in %.0fs",
            item.id,
            conv.id,
            max(0.0, sent_at + _RECEIPT_TIMEOUT_S - now),
        )
        self._start_receipt_watch(
            conv.id,
            item.id,
            pending_inputs.pending_id_for_stable_id(conv.id, item.id)
            or pending_inputs.make_pending_id(conv.id, item.id),
            max(0.0, sent_at + _RECEIPT_TIMEOUT_S - now),
            sent_at=sent_at,
        )

    async def _end_hold(self, session_id: str, item_id: str, sent_at: float | None) -> None:
        """Let the inputs behind a submitted one whose echo is late go out, and say why."""
        current = await asyncio.to_thread(self.conversations.get_item, session_id, item_id)
        if current is None or current.status != "incomplete":
            return
        self._released.add((current_workspace_id(), session_id, item_id))
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        if conv is None:
            return
        _logger.warning(
            "Saved input %s for session %s has had no transcript echo %.0fs after it was "
            "sent; the inputs behind it go out without waiting for it",
            item_id,
            session_id,
            time.time() - sent_at if sent_at is not None else _RECEIPT_HOLD_S,
            extra={"session_id": session_id},
        )
        if conv.host_id is not None:
            wake_startup_worker(conv.host_id)
        if (drain := self._drains.get((current_workspace_id(), session_id))) is not None:
            drain[1].set()

    async def _wait_out_busy_turn(self, session_id: str, sent_at: float) -> None:
        """Wait while the session is mid-turn, so an input Claude holds for it isn't failed."""
        waited = False
        while time.time() - sent_at < _RECEIPT_BUSY_CAP_S:
            conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
            if conv is None or not session_is_busy(conv):
                break
            waited = True
            await asyncio.sleep(_RECEIPT_BUSY_RECHECK_S)
        if waited:
            await asyncio.sleep(_RECEIPT_IDLE_GRACE_S)

    async def _expire_unconfirmed(
        self,
        session_id: str,
        item_id: str,
        pending_id: str,
        *,
        delay: float,
        sent_at: float | None = None,
    ) -> None:
        """Fail a submitted input whose transcript echo never came, freeing the ones behind it."""
        hold = (
            delay
            if sent_at is None
            else min(delay, max(0.0, sent_at + _RECEIPT_HOLD_S - time.time()))
        )
        if hold < delay:
            await asyncio.sleep(hold)
            await self._end_hold(session_id, item_id, sent_at)
        await asyncio.sleep(delay - hold)
        await self._wait_out_busy_turn(session_id, time.time() if sent_at is None else sent_at)
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        if conv is None:
            return
        cancelled = conv.labels.get(STARTUP_LABEL) == "cancelled"
        current = await asyncio.to_thread(self.conversations.get_item, session_id, item_id)
        if (
            not cancelled
            and current is not None
            and automatic_kind(current, session_id) is not None
        ):
            if await self._expire_automatic(
                session_id, current, expected="incomplete", counted=False
            ):
                pending_inputs.resolve(session_id, pending_id)
                if conv.host_id is not None:
                    wake_startup_worker(conv.host_id)
                if (drain := self._drains.get((current_workspace_id(), session_id))) is not None:
                    drain[1].set()
            return
        # The echo replaces the row, so only an input still awaiting it changes here.
        if not await asyncio.to_thread(
            self.conversations.transition_pending_input,
            session_id,
            item_id,
            expected="incomplete",
            status=None if cancelled else "failed",
        ):
            return
        # Its queued bubble now renders from the failed row instead.
        pending_inputs.resolve(session_id, pending_id)
        if not cancelled:
            await self._report_failure(
                session_id, f"unconfirmed_{item_id}", _UNCONFIRMED_INPUT_NOTE, publish_status=False
            )
        if conv.host_id is not None:
            wake_startup_worker(conv.host_id)
        if (drain := self._drains.get((current_workspace_id(), session_id))) is not None:
            drain[1].set()

    async def _fail_or_expire(
        self, session_id: str, item: ConversationItem, *, expected: str
    ) -> bool:
        """Fail an undeliverable input a person sent; an automatic one expires. Returns failed."""
        if automatic_kind(item, session_id) is not None:
            await self._expire_automatic(session_id, item, expected=expected)
            return False
        return await asyncio.to_thread(
            self.conversations.transition_pending_input,
            session_id,
            item.id,
            expected=expected,
            status="failed",
        )

    async def _expire_automatic(
        self, session_id: str, item: ConversationItem, *, expected: str, counted: bool = True
    ) -> bool:
        """
        Drop an automatic input and count it toward the session's catch-up note.

        :param counted: ``False`` for one already submitted, which the agent may
            have received, so the note doesn't report it as missed.
        """
        if not await asyncio.to_thread(
            self.conversations.transition_pending_input,
            session_id,
            item.id,
            expected=expected,
            status=None,
        ):
            return False
        pending_inputs.resolve(session_id, pending_inputs.make_pending_id(session_id, item.id))
        kind = automatic_kind(item, session_id)
        session_queue_stats.record(session_id, session_queue_stats.input_class(kind), "dropped")
        _logger.warning(
            "Expired automatic %s message %s for session %s", kind, item.id, session_id
        )
        if not counted or automatic_kind(item, session_id) == CATCH_UP:
            return True
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        since, count = _expired_ledger(conv) or (item.created_at, 0)
        with contextlib.suppress(ConversationNotFoundError):
            await asyncio.to_thread(
                self.conversations.set_labels,
                session_id,
                {EXPIRED_AUTOMATIC_LABEL: f"{min(since, item.created_at)}:{count + 1}"},
            )
        return True

    async def _expire_stale(self, session_id: str) -> bool:
        """Expire every queued automatic input older than the expiry window."""
        before = time.time() - _automatic_ttl_s()
        expired = False
        for item in await asyncio.to_thread(self.conversations.list_pending_inputs, session_id):
            kind = automatic_kind(item, session_id)
            if (
                item.status == "in_progress"
                and kind not in (None, CATCH_UP)
                and item.created_at < before
            ):
                expired |= await self._expire_automatic(session_id, item, expected="in_progress")
        return expired

    async def _catch_up(self, app: Any, session_id: str, user_id: str | None) -> None:
        """Queue one catch-up note once a session that missed automatic turns takes input."""
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        ledger = _expired_ledger(conv)
        if conv is None or conv.archived or ledger is None:
            return
        items = await asyncio.to_thread(self.conversations.list_pending_inputs, session_id)
        if any(automatic_kind(item, session_id) == CATCH_UP for item in items):
            return
        since, count = ledger
        from omnigent.server.system_turns import system_turn

        text = system_turn(
            catch_up_message(
                since=since, count=count, now=time.time(), on_board=conv.project_id is not None
            ),
            "Catch-up",
        )
        await self.enqueue(
            session_id,
            SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "stable_id": uuid5(
                        NAMESPACE_URL, f"catch-up:{session_id}:{since}:{count}"
                    ).hex,
                    "content": [{"type": "input_text", "text": text}],
                },
            ),
            user_id=user_id,
            headers=Headers(),
            first=False,
            automatic=CATCH_UP,
        )
        await self.deliver_pending(app, session_id)

    async def _failed_input(self, session_id: str, pending_id: str) -> ConversationItem | None:
        for item in await asyncio.to_thread(self.conversations.list_pending_inputs, session_id):
            if (
                item.status == "failed"
                and pending_inputs.make_pending_id(session_id, item.id) == pending_id
            ):
                return item
        return None

    async def retry_one(self, app: Any, session_id: str, pending_id: str) -> bool:
        """Queue one undelivered input again; ``False`` when it isn't undelivered any more."""
        from omnigent.server.routes.sessions import _publish_inputs_failed

        item = await self._failed_input(session_id, pending_id)
        if item is None or not await asyncio.to_thread(
            self.conversations.transition_pending_input,
            session_id,
            item.id,
            expected="failed",
            status="in_progress",
        ):
            return False
        _publish_inputs_failed(session_id)
        await self.deliver_pending(app, session_id)
        return True

    async def dismiss(self, session_id: str, pending_id: str) -> bool:
        """Remove one undelivered input; ``False`` when it isn't undelivered any more."""
        from omnigent.server.routes.sessions import _publish_inputs_failed

        item = await self._failed_input(session_id, pending_id)
        if item is None or not await asyncio.to_thread(
            self.conversations.transition_pending_input,
            session_id,
            item.id,
            expected="failed",
            status=None,
        ):
            return False
        # Other open chats re-read the undelivered list and drop it too.
        _publish_inputs_failed(session_id)
        return True

    async def retry(self, session_id: str) -> bool:
        changed = False
        for item in await asyncio.to_thread(self.conversations.list_pending_inputs, session_id):
            if item.status == "failed":
                changed |= await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    item.id,
                    expected="failed",
                    status="in_progress",
                )
        return changed

    async def cancel(self, session_id: str) -> None:
        items = await asyncio.to_thread(self.conversations.list_pending_inputs, session_id)
        labels = await asyncio.to_thread(
            self.conversations.get_labels, session_id, (STARTUP_LABEL,)
        )
        if not items and labels.get(STARTUP_LABEL) != "pending":
            return
        key = (current_workspace_id(), session_id)
        interrupted = await to_thread_joined(
            self.conversations.settle_pending_inputs, session_id, cancel=True
        )
        task = self._deliveries.get(key)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        conv = (
            await asyncio.to_thread(self.conversations.get_conversation, session_id)
            if interrupted
            else None
        )
        listed = {item.id: item for item in items}
        for item_id in interrupted:
            pending_inputs.mark_interrupted(
                session_id, [pending_inputs.make_pending_id(session_id, item_id)]
            )
            # One saved after the listing is armed by the session's next recovery pass.
            if conv is not None and item_id in listed:
                self._watch_receipt(conv, listed[item_id])
        if (drain := self._drains.get(key)) is not None:
            drain[1].set()

    async def _report_failure(
        self, session_id: str, failure_id: str, message: str, *, publish_status: bool = True
    ) -> None:
        """Record a startup failure in the transcript and, by default, the session's status."""
        from omnigent.server.routes.sessions import (
            _publish_inputs_failed,
            _publish_sandbox_status,
            _publish_status,
        )

        if await asyncio.to_thread(self.conversations.get_conversation, session_id) is None:
            return

        await asyncio.to_thread(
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
        )
        if publish_status:
            _publish_sandbox_status(session_id, "failed", message)
            _publish_status(session_id, "failed", failure_origin="startup_input_failed")
        else:
            # Open chats still show the input as queued; let them re-read it.
            _publish_inputs_failed(session_id)

    async def shutdown(self) -> None:
        tasks = [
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
