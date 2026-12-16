"""Turn execution seam between the Huddle coordinator and participant sessions."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from omnigent.entities import ConversationItem, MessageData
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_aliases import is_native_harness
from omnigent.runtime import session_stream
from omnigent.server.huddles.protocol import extract_message_text
from omnigent.stores.conversation_store import ConversationStore

# A turn with no stream activity for this long is treated as hung. Time spent
# waiting on a user approval or question does not count.
HUDDLE_TURN_IDLE_TIMEOUT_S = 20 * 60.0
_SUBSCRIBE_TIMEOUT_S = 5.0
_ITEM_PAGE_SIZE = 200
# Native harnesses mirror the final message shortly after reporting idle.
_FINAL_TEXT_RETRIES = 6
_FINAL_TEXT_RETRY_DELAY_S = 0.5

# A turn-end signal this soon after dispatch, before the turn was seen running,
# belongs to the session's previous turn (e.g. one that was just interrupted).
_STALE_TURN_END_WINDOW_S = 5.0

_TEXT_DELTA_EVENTS = frozenset({"response.output_text.delta", "external_output_text_delta"})


@dataclass
class _PendingTurn:
    """A dispatched turn waiting for its session's confirmed end."""

    dispatched_at: float
    ended: asyncio.Future[tuple[str, str | None]]
    wake: asyncio.Event
    # The turn was seen running or producing output since dispatch.
    saw_activity: bool = False
    # A turn-end that arrived too early to trust without checking the transcript.
    unconfirmed: tuple[str, str | None] | None = None


@dataclass(frozen=True)
class TurnOutcome:
    """Result of executing a single turn on a participant child session."""

    text: str
    child_item_id: str | None = None


class HuddleTurnInterruptedError(OmnigentError):
    """The participant's turn was interrupted before it produced a response."""

    def __init__(self, message: str = "Participant turn was interrupted") -> None:
        super().__init__(message, code=ErrorCode.CONFLICT)


class HuddleTurnExecutor(Protocol):
    """Execution seam driving individual participant child sessions."""

    async def execute_turn(
        self,
        child_session_id: str,
        prompt: str,
        *,
        on_delta: Callable[[str], None],
        on_awaiting_input: Callable[[bool], None] | None = None,
        acting_user_id: str | None = None,
    ) -> TurnOutcome:
        """Send *prompt* to *child_session_id*, stream deltas, and return the final text."""
        ...

    async def cancel_turn(
        self,
        child_session_id: str,
        *,
        acting_user_id: str | None = None,
    ) -> None:
        """Interrupt any currently streaming turn on *child_session_id*."""
        ...

    async def prepare_directory(
        self,
        host_id: str | None,
        directory_path: str,
    ) -> str:
        """Ensure *directory_path* exists on *host_id* and return its path."""
        ...


def _event_error_message(event: dict[str, Any], fallback: str) -> str:
    error = event.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or fallback)
    return str(error or event.get("message") or fallback)


def _assistant_item_text(item: object) -> str:
    """The text of a committed assistant message item on the stream, else ``""``."""
    if not isinstance(item, dict) or item.get("type") != "message":
        return ""
    if item.get("role") != "assistant":
        return ""
    content = item.get("content")
    if not isinstance(content, list):
        return ""
    parts = [
        block["text"]
        for block in content
        if isinstance(block, dict)
        and block.get("type") in {"output_text", "text"}
        and isinstance(block.get("text"), str)
    ]
    return "\n".join(parts).strip()


class ServerHuddleTurnExecutor:
    """Production executor dispatching turns into real Omnigent child sessions."""

    def __init__(
        self,
        *,
        app_getter: Callable[[], Any],
        conversation_store: ConversationStore,
        host_registry: Any = None,
        idle_timeout_s: float = HUDDLE_TURN_IDLE_TIMEOUT_S,
    ) -> None:
        self._app_getter = app_getter
        self._conversation_store = conversation_store
        self._host_registry = host_registry
        self._idle_timeout_s = idle_timeout_s
        self._pending_turns: dict[str, _PendingTurn] = {}

    def turn_ended(self, child_session_id: str, outcome: str, output: str | None) -> None:
        """
        Record that a participant's native harness confirmed its turn finished.

        A terminal session shows ``idle`` at every lull (a permission prompt,
        a pause in its transcript), so its status alone never ends a huddle
        turn; this call, made where the server decides a child's turn is
        over, does.

        :param outcome: ``"completed"``, ``"failed"`` or ``"cancelled"``.
        :param output: The harness's own final text or error report, if any.
        """
        turn = self._pending_turns.get(child_session_id)
        if turn is None or turn.ended.done():
            return
        if turn.saw_activity or time.monotonic() - turn.dispatched_at >= _STALE_TURN_END_WINDOW_S:
            turn.ended.set_result((outcome, output))
        else:
            # Possibly the previous turn's late report; the waiter checks.
            turn.unconfirmed = (outcome, output)
        turn.wake.set()

    async def prepare_directory(self, host_id: str | None, directory_path: str) -> str:
        if host_id is None:
            # Never created on the server's own disk from a client-supplied path.
            raise OmnigentError(
                "Competition needs a connected host for the competitors' directories",
                code=ErrorCode.INVALID_INPUT,
            )
        host_registry = self._host_registry
        host_conn = host_registry.get(host_id) if host_registry is not None else None
        if host_registry is None or host_conn is None:
            raise OmnigentError(
                "The huddle's host is offline; reconnect it and try again",
                code=ErrorCode.CONFLICT,
            )
        from omnigent.server.routes.hosts import _proxy_create_dir

        result = await _proxy_create_dir(
            host_registry=host_registry,
            host_conn=host_conn,
            path=directory_path,
        )
        if result.get("status") != "ok":
            raise OmnigentError(
                result.get("error") or f"Failed to create directory {directory_path!r}",
                code=ErrorCode.INTERNAL_ERROR,
            )
        return str(result.get("path") or directory_path)

    async def _dispatch(
        self,
        child_session_id: str,
        event_type: str,
        data: dict[str, Any],
        *,
        acting_user_id: str | None,
    ) -> None:
        """Submit a session event through the server's own handler as the acting user."""
        from starlette.requests import Request

        from omnigent.server.schemas import SessionEventInput

        app = self._app_getter()
        dispatch = getattr(app.state, "session_event_dispatch", None)
        if dispatch is None:
            raise OmnigentError(
                "Session event dispatch is not available on this server",
                code=ErrorCode.INTERNAL_ERROR,
            )
        # Identity travels as an argument, so no credential has to be forged.
        request = Request({"type": "http", "app": app, "headers": []})
        await dispatch(
            request,
            child_session_id,
            SessionEventInput(type=event_type, data=data),
            acting_user_id=acting_user_id,
        )

    async def _latest_item_id(self, child_session_id: str) -> str | None:
        page = await asyncio.to_thread(
            self._conversation_store.list_items, child_session_id, limit=1, order="desc"
        )
        return page.data[0].id if page.data else None

    async def _final_assistant_message(
        self, child_session_id: str, after_item_id: str | None
    ) -> ConversationItem | None:
        """The last assistant message committed after *after_item_id*, if any."""
        last: ConversationItem | None = None
        cursor = after_item_id
        while True:
            page = await asyncio.to_thread(
                self._conversation_store.list_items,
                child_session_id,
                limit=_ITEM_PAGE_SIZE,
                after=cursor,
                order="asc",
            )
            for item in page.data:
                if (
                    item.type == "message"
                    and isinstance(item.data, MessageData)
                    and item.data.role == "assistant"
                    and extract_message_text(item)
                ):
                    last = item
            if not page.has_more or not page.data:
                return last
            cursor = page.data[-1].id

    async def execute_turn(
        self,
        child_session_id: str,
        prompt: str,
        *,
        on_delta: Callable[[str], None],
        on_awaiting_input: Callable[[bool], None] | None = None,
        acting_user_id: str | None = None,
    ) -> TurnOutcome:
        child = await asyncio.to_thread(
            self._conversation_store.get_conversation, child_session_id
        )
        if child is None:
            raise OmnigentError("The participant's session was deleted", code=ErrorCode.NOT_FOUND)
        # Terminal harnesses end a turn through ``turn_ended``; the others
        # through the response events on their stream.
        native = is_native_harness(child.harness_override)
        anchor_item_id = await self._latest_item_id(child_session_id)

        turn = _PendingTurn(
            dispatched_at=time.monotonic(),
            ended=asyncio.get_running_loop().create_future(),
            wake=asyncio.Event(),
        )
        subscribed = asyncio.Event()
        streamed_chunks: list[str] = []
        awaiting_input = False
        last_activity = time.monotonic()
        last_message_id: object = None
        chars_since_message = 0

        def set_awaiting(value: bool) -> None:
            nonlocal awaiting_input
            if value == awaiting_input:
                return
            awaiting_input = value
            if on_awaiting_input is not None:
                on_awaiting_input(value)

        def emit(text: str) -> None:
            nonlocal chars_since_message
            turn.saw_activity = True
            streamed_chunks.append(text)
            chars_since_message += len(text)
            on_delta(text)

        def end(outcome: str, output: str | None = None) -> None:
            if not turn.ended.done():
                turn.ended.set_result((outcome, output))
            turn.wake.set()

        async def on_subscribed() -> tuple[dict[str, Any], ...]:
            subscribed.set()
            return ()

        async def watch() -> None:
            nonlocal last_activity, last_message_id, chars_since_message
            running = False
            try:
                async for event in session_stream.subscribe(
                    child_session_id, on_subscribed=on_subscribed
                ):
                    if not isinstance(event, dict):
                        continue
                    last_activity = time.monotonic()
                    event_type = event.get("type")
                    if event_type in _TEXT_DELTA_EVENTS:
                        delta = event.get("delta")
                        if isinstance(delta, str) and delta:
                            message_id = event.get("message_id")
                            if streamed_chunks and message_id != last_message_id:
                                emit("\n\n")
                            last_message_id = message_id
                            emit(delta)
                    elif event_type == "response.output_item.done":
                        text = _assistant_item_text(event.get("item"))
                        if text and chars_since_message == 0:
                            # A harness that streams no deltas still shows each
                            # message as it lands.
                            emit(("\n\n" if streamed_chunks else "") + text)
                        if text:
                            chars_since_message = 0
                            last_message_id = None
                    elif event_type == "response.elicitation_request":
                        set_awaiting(True)
                    elif event_type == "response.elicitation_resolved":
                        set_awaiting(False)
                    elif event_type == "session.interrupted":
                        end("cancelled")
                    elif event_type == "session.status":
                        status = event.get("status")
                        if status == "running":
                            turn.saw_activity = running = True
                            set_awaiting(False)
                        elif status == "failed":
                            end(
                                "failed", _event_error_message(event, "Participant session failed")
                            )
                        elif status == "idle" and not native and running:
                            end("completed")
                    elif native:
                        continue
                    elif event_type == "response.completed":
                        end("completed")
                    elif event_type == "response.failed":
                        end("failed", _event_error_message(event, "Participant turn failed"))
                    elif event_type == "response.cancelled":
                        end("cancelled")
            except session_stream.SubscriberOverflowError:
                end("failed", "Lost the participant's event stream")

        watcher = asyncio.create_task(watch(), name=f"huddle-watch-{child_session_id}")
        self._pending_turns[child_session_id] = turn
        try:
            await asyncio.wait_for(subscribed.wait(), timeout=_SUBSCRIBE_TIMEOUT_S)
            await self._dispatch(
                child_session_id,
                "message",
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": prompt}],
                    "user_authored": False,
                },
                acting_user_id=acting_user_id,
            )
            turn.dispatched_at = last_activity = time.monotonic()
            while not turn.ended.done():
                idle_for = time.monotonic() - last_activity
                if idle_for >= self._idle_timeout_s and not awaiting_input:
                    with contextlib.suppress(Exception):
                        await self.cancel_turn(child_session_id, acting_user_id=acting_user_id)
                    raise OmnigentError(
                        f"No activity for {int(self._idle_timeout_s // 60)} minutes; "
                        "the turn was stopped",
                        code=ErrorCode.INTERNAL_ERROR,
                    )
                wait_s = min(max(1.0, self._idle_timeout_s - idle_for), 30.0)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(turn.wake.wait(), timeout=wait_s)
                turn.wake.clear()
                early, turn.unconfirmed = turn.unconfirmed, None
                if early is not None and not turn.ended.done():
                    # Trust an early "completed" only once this turn's reply exists.
                    replied = await self._final_assistant_message(child_session_id, anchor_item_id)
                    if early[0] != "completed" or replied is not None:
                        turn.ended.set_result(early)
            outcome, output = turn.ended.result()
        finally:
            if self._pending_turns.get(child_session_id) is turn:
                del self._pending_turns[child_session_id]
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
            set_awaiting(False)

        if outcome == "failed":
            raise OmnigentError(output or "Participant turn failed", code=ErrorCode.INTERNAL_ERROR)
        if outcome == "cancelled":
            raise HuddleTurnInterruptedError()

        final: ConversationItem | None = None
        for attempt in range(_FINAL_TEXT_RETRIES):
            final = await self._final_assistant_message(child_session_id, anchor_item_id)
            if final is not None:
                break
            if attempt < _FINAL_TEXT_RETRIES - 1:
                await asyncio.sleep(_FINAL_TEXT_RETRY_DELAY_S)
        if final is not None:
            return TurnOutcome(text=extract_message_text(final), child_item_id=final.id)
        fallback = (output or "").strip() or "".join(streamed_chunks).strip()
        return TurnOutcome(text=fallback, child_item_id=None)

    async def cancel_turn(
        self,
        child_session_id: str,
        *,
        acting_user_id: str | None = None,
    ) -> None:
        # Best effort: a session that already stopped has nothing to interrupt.
        with contextlib.suppress(OmnigentError):
            await self._dispatch(child_session_id, "interrupt", {}, acting_user_id=acting_user_id)
