"""Executor that delivers Omnigent web/mobile turns into a native Antigravity agy.

``omnigent antigravity`` runs the Antigravity ``agy`` CLI in a runner-owned tmux
terminal and mirrors its transcript into the Omnigent session via the RPC read
driver (the read path). This executor is the **write path**: when a turn is
submitted from the Omnigent web/mobile UI it delivers the user's message by
TYPING IT INTO the agy TUI pane over tmux
(:func:`omnigent.harnesses.antigravity_native.bridge.inject_user_message_via_tui`), exactly
like the **claude**/**codex** native bridges drive their vendor panes. agy then
runs a real model turn and its reply flows back through the read driver.

**Why typing into the TUI, not headless ``SendUserCascadeMessage`` RPC
(#1156/#1158).** Typing into the TUI gives true parity with claude/codex native:
the turn RENDERS in the agy TUI AND lands on the SAME cascade the TUI displays,
so the agy TUI and the Omnigent web mirror share ONE conversation in both
directions. The prior headless RPC path delivered onto a separate
``StartCascade`` cascade the TUI never showed — so the agy TUI never echoed web
turns (#1156) and TUI-typed turns never mirrored to the web (#1158). agy records
a TUI-typed turn as a real ``CORTEX_STEP_TYPE_USER_INPUT`` step (what the read
driver keys on); the careful inject (empty-box check + bracketed paste +
footer-verified submit) handles the attended-TUI race. RPC remains the
read/control transport only (``StreamAgentStateUpdates`` /
``GetAllCascadeTrajectories`` / ``CancelCascadeInvocation`` /
``HandleCascadeUserInteraction``). The same path serves mid-turn steering.

Because agy owns its own model loop and emits output via the read path, this
executor:

* does NOT stream (``supports_streaming() -> False``) — the read driver posts the
  assistant message;
* yields a single :class:`TurnComplete` with ``response=None`` once agy's own run
  status shows the turn finished, not when the text is typed (fabricating text
  here would double the read driver's mirrored message). A turn that ended in
  ERROR, or is unconfirmed at the wait budget, yields a session-preserving
  :class:`ExecutorError` instead, and a stopped one :class:`TurnCancelled`;
* supports a live message queue (``supports_live_message_queue() -> True``) — a
  mid-turn web message is delivered over the same RPC, which is how web steering
  works.

**Per-turn model (the load-bearing detail).** ``SendUserCascadeMessage`` REQUIRES
a ``planModel`` enum per turn (omitting it errors "neither PlanModel nor
RequestedModel specified"), and the enum names are version-volatile so they are
NEVER hardcoded. The executor resolves the model at runtime in two tiers
(design §10.4): (1) echo agy's CURRENT model from the latest ``USER_INPUT`` step's
``userInput.userConfig.plannerConfig.planModel`` (a string on the live wire, with
the older ``requestedModel.model`` shape as a fallback) reflecting the user's TUI
``/model`` choice without new plumbing; (2) on a first turn / when no
prior model is observable, fall back to the ``recommended`` entry from
``GetAvailableModels``. The Omnigent ``ExecutorConfig.model``/``reasoning_effort``
stay informational on this write path — agy's own model selection determines the
turn's model and thinking budget and cannot be overridden from here.

Attachment note: the RPC turn text takes plain text, so an image/file attachment
on a web turn is materialized to a file under the bridge dir and referenced by
absolute path (``[Attached: <path>]``) so agy can open it with its Read tool —
mirroring cursor-native. Any prose the user typed is sent alongside the marker.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import threading
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeVar

import httpx
from filelock import Timeout

from omnigent.harnesses.antigravity_native.bridge import (
    ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR,
    ANTIGRAVITY_NATIVE_REQUEST_SESSION_ID_ENV_VAR,
    AgyDeliveryStoppedAfterSubmitError,
    AgyDeliveryStoppedError,
    AgyDeliveryStoppedWithDraftError,
    AgyExistingDraftError,
    AgyMessageNotSentError,
    agy_no_turn_command,
    agy_terminal_alive,
    agy_turn_on_screen,
    inject_user_message_via_tui,
    is_placeholder_conversation_id,
    read_bridge_state,
    read_completed_agy_turn,
)
from omnigent.harnesses.antigravity_native.interrupt import (
    agy_interrupt_lock,
    stop_running_agy_turn,
)
from omnigent.harnesses.antigravity_native.reader import (
    _QUIESCENT_TICKS_TO_CLOSE,
    _cascade_is_idle,
    _is_cancelled_planner_error,
    _is_tool_step,
    _is_user_turn_step,
    _parse_activity_timestamp,
    _running_root_cascade_id,
    _step_is_error_planner,
    _typed_root_cascade,
)
from omnigent.harnesses.antigravity_native.rpc import (
    _RPC_CALL_TIMEOUT_S,
    get_all_cascade_trajectories,
    get_trajectory_steps,
    resolve_language_server_port,
)
from omnigent.inner._subprocess_lifecycle import await_cleanup_task, await_joined
from omnigent.inner.executor import (
    EnqueuedContent,
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    InjectionDeliveryAmbiguous,
    InterruptOutcome,
    Message,
    ToolSpec,
    TurnCancelled,
    TurnComplete,
    describe_exception,
)
from omnigent.llms.errors import PermanentLLMError
from omnigent.util.reasoning_effort import ANTIGRAVITY_EFFORTS, validate_effort_or_llm_error

_logger = logging.getLogger(__name__)

# agy step type for a committed user turn; its ``userConfig`` carries the model
# the user was on for that turn (the tier-1 model-echo source, design §10.4).
_USER_INPUT_STEP_TYPE = "CORTEX_STEP_TYPE_USER_INPUT"
# agy step type for the model's response; ERROR status means the turn failed.
_PLANNER_RESPONSE_STEP_TYPE = "CORTEX_STEP_TYPE_PLANNER_RESPONSE"

# Seconds between reads of agy's run status while a delivered turn runs.
_TURN_POLL_INTERVAL_S = 1.0
# How long agy may take to show it started the delivered turn.
_TURN_START_TIMEOUT_S = 60.0
# Quiet reads after which one of agy's own commands, such as ``/clear``, is done.
_NO_TURN_QUIET_READS = 3
# How long agy's run status may stay unreadable before the turn fails.
_TURN_UNREADABLE_TIMEOUT_S = 60.0
# Ceiling on one turn's wait, also kept under the harness idle watchdog (see below).
_TURN_COMPLETION_TIMEOUT_S = 3000.0
# The idle watchdog would replay a turn that emitted nothing, re-typing it into agy.
_IDLE_WATCHDOG_MARGIN_S = 60.0
# A short watchdog keeps this share of itself as its margin, leaving the turn a window.
_IDLE_WATCHDOG_MARGIN_FRACTION = 0.25
# How long the turn may still look at agy once when delivery spent its whole budget.
_TURN_READ_GRACE_S = 0.5
_INTERRUPT_CONFIRM_TIMEOUT_S = 2.5
_STOP_STATUS_READ_TIMEOUT_S = 0.5
_CANCEL_FENCE_TIMEOUT_S = _RPC_CALL_TIMEOUT_S + 1.0


@dataclass
class _TurnInterrupt:
    """Stop state belonging to a single registered turn."""

    generation: int = 0
    requested: asyncio.Event = field(default_factory=asyncio.Event)
    typing_stop: threading.Event = field(default_factory=threading.Event)
    outcome: asyncio.Future[InterruptOutcome] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )
    deadline: float | None = None
    interrupted_at: str | None = None
    typed_at: datetime | None = None
    running_cascade_id: str | None = None
    running_input_at: datetime | None = None


@dataclass(frozen=True)
class _AgyRunStatus:
    """
    agy's own run status for the session's cascade, from its summary.

    :param running: ``False`` only when agy reports the cascade idle.
    :param user_input_at: When agy last recorded user input on the cascade.
    :param cascade_id: The cascade the status was read for.
    """

    running: bool
    user_input_at: datetime | None
    cascade_id: str = ""
    running_root_id: str | None = None
    running_root_input_at: datetime | None = None


def _turn_error(steps: list[dict[str, object]]) -> str | None:
    """
    Return why agy's latest turn failed, from the steps of its cascade.

    The latest turn runs from the last user input. It failed when its last planner
    step ended in ERROR, the same failure the reader reports for the turn.

    :param steps: The cascade's steps, as ``GetCascadeTrajectorySteps`` returns them.
    :returns: The failure, or ``None`` when the latest turn did not end in ERROR.
    """
    turn_steps = steps
    for index in range(len(steps) - 1, -1, -1):
        if _is_user_turn_step(steps[index]):
            turn_steps = steps[index + 1 :]
            break
    planners = [step for step in turn_steps if step.get("type") == _PLANNER_RESPONSE_STEP_TYPE]
    if not planners or not _step_is_error_planner(planners[-1]):
        return None
    planner = planners[-1].get("plannerResponse")
    detail = (
        planner.get("error") or planner.get("errorMessage") if isinstance(planner, dict) else None
    )
    if isinstance(detail, str) and detail.strip():
        return f"agy's model ended the turn with an error: {detail.strip()}"
    return "agy's model ended the turn with an error"


def _turn_cancelled(steps: list[dict[str, object]]) -> bool:
    """Recognize a cancellation closing the latest user turn."""
    for step in reversed(steps):
        if _is_user_turn_step(step):
            break
        if _is_cancelled_planner_error(step):
            return True
        if step.get("type") == _PLANNER_RESPONSE_STEP_TYPE and step.get("status") in (
            "CORTEX_STEP_STATUS_DONE",
            "CORTEX_STEP_STATUS_ERROR",
        ):
            return False
        if _is_tool_step(step) and step.get("status") == "CORTEX_STEP_STATUS_CANCELED":
            return True
    return False


_T = TypeVar("_T")


class _ReadOutlastedBudget(Exception):
    """A read of agy was still outstanding when the turn's wait budget ran out."""


async def _read_within(
    read_until: float, read: Callable[..., _T], *args: object, **kwargs: object
) -> _T:
    """
    Run a blocking read of agy in a thread, giving up on it at *read_until*.

    An abandoned read finishes in its thread and its result is dropped.

    :param read_until: When to give up, on :func:`time.monotonic`.
    :param read: Blocking function, e.g. ``agy_terminal_alive``.
    :param args: Its positional arguments.
    :returns: What *read* returned.
    :raises _ReadOutlastedBudget: When *read* is still running at the deadline.
    """
    remaining_s = read_until - time.monotonic()
    if remaining_s <= 0:
        raise _ReadOutlastedBudget
    task = asyncio.ensure_future(asyncio.to_thread(read, *args, **kwargs))
    try:
        done, _ = await asyncio.wait({task}, timeout=remaining_s)
    except asyncio.CancelledError:
        task.cancel()
        raise
    if not done:
        task.cancel()
        raise _ReadOutlastedBudget
    return task.result()


def _turn_wait_budget_s() -> float:
    """
    Return how long a turn may wait for agy, staying under the harness idle watchdog.

    The margin is :data:`_IDLE_WATCHDOG_MARGIN_S`, or a quarter of a watchdog
    shorter than four margins, so a short watchdog still leaves a turn time to finish.

    :returns: Seconds, e.g. ``3000.0`` under the default one-hour watchdog, or
        ``22.5`` under a 30-second one.
    """
    from omnigent.runtime.harnesses import _scaffold

    watchdog_s = _scaffold._TURN_IDLE_TIMEOUT_S
    if watchdog_s <= 0:
        return _TURN_COMPLETION_TIMEOUT_S
    margin_s = min(_IDLE_WATCHDOG_MARGIN_S, watchdog_s * _IDLE_WATCHDOG_MARGIN_FRACTION)
    return min(_TURN_COMPLETION_TIMEOUT_S, watchdog_s - margin_s)


class AntigravityNativeExecutor(Executor):
    """
    Harness-side executor for ``omnigent antigravity`` web UI turns.

    Delivers the latest web/mobile user message to the running agy over its
    connect-RPC ``SendUserCascadeMessage``; agy's reply is mirrored back by the
    RPC read driver.

    :param bridge_dir: Optional bridge directory override. ``None``
        reads :data:`ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR`.
    """

    def __init__(self, bridge_dir: Path | None = None) -> None:
        self._bridge_dir = bridge_dir or _bridge_dir_from_env()
        self._request_session_id = _request_session_id_from_env()
        # Serializes _deliver so a concurrent run_turn (initiating message) and
        # enqueue_session_message (mid-turn steer, live message queue) don't send
        # to agy at once or deliver out of order.
        self._send_lock = asyncio.Lock()
        # Conversation id used to discover the agy connect-RPC port.
        self._status_target: tuple[str, int] | None = None
        self._status_target_lock = threading.Lock()
        self._status_read_generation = 0
        # How many deliveries began, and when the latest began typing, so a turn's
        # wait can tell that a steer followed the input it is waiting on.
        self._deliveries = 0
        self._last_delivery_typed_at: datetime | None = None
        self._last_delivery_began = 0.0
        # Set by interrupt_session, so a stopped turn stops waiting on agy.
        self._turn_interrupt: _TurnInterrupt | None = None
        self._turn_generation = 0

    def supports_streaming(self) -> bool:
        """:returns: ``False`` — assistant output is emitted by the RPC read driver."""
        return False

    def supports_live_message_queue(self) -> bool:
        """:returns: ``True`` — a mid-turn web message is delivered over the same turn-send RPC."""
        return True

    async def enqueue_session_message(self, session_key: str, content: EnqueuedContent) -> bool:
        """
        Steer an active native Antigravity turn by delivering another message.

        Mid-turn web steering uses the exact same RPC turn-send path as
        :meth:`run_turn` (``SendUserCascadeMessage``), so the two need no
        special-casing.

        :param session_key: Adapter session key. Unused; the native bridge is
            per conversation.
        :param content: User-supplied content (string or content blocks).
        :returns: ``True`` when agy accepted the steering message, ``False``
            when there was no text to send or agy never got it.
        :raises InjectionDeliveryAmbiguous: When delivery failed after a submit key,
            so agy may already hold the message and it must not be resent.
        """
        del session_key
        text = _content_to_text(content, self._bridge_dir)
        if not text:
            return False
        turn = self._turn_interrupt
        stop = threading.Event() if turn is None else turn.typing_stop
        try:
            failure, _ = await self._deliver(
                text, stop=stop, records_input=not agy_no_turn_command(text)
            )
        except AgyDeliveryStoppedWithDraftError as exc:
            raise InjectionDeliveryAmbiguous(str(exc)) from exc
        except AgyDeliveryStoppedError:
            return False
        except AgyDeliveryStoppedAfterSubmitError as exc:
            raise InjectionDeliveryAmbiguous(str(exc)) from exc
        if failure is None:
            return True
        if failure.undelivered:
            return False
        raise InjectionDeliveryAmbiguous(failure.message)

    def interrupt_requires_confirmation(self) -> bool:
        """The adapter must wait for agy to confirm the stop."""
        return True

    async def interrupt_session(self, session_key: str) -> bool:
        """Return whether the turn stopped or had already finished."""
        return await self.interrupt_session_outcome(session_key) is not InterruptOutcome.FAILED

    async def interrupt_session_outcome(self, session_key: str) -> InterruptOutcome:
        """Stop the registered turn or confirm it finished on its own."""
        del session_key
        turn = self._turn_interrupt
        if turn is None:
            return await self._confirm_finished_turn(None)
        deadline = time.monotonic() + _INTERRUPT_CONFIRM_TIMEOUT_S
        turn.deadline = deadline if turn.deadline is None else min(turn.deadline, deadline)
        if turn.interrupted_at is None:
            turn.interrupted_at = (
                datetime.fromtimestamp(time.time(), UTC).isoformat().replace("+00:00", "Z")
            )
        turn.requested.set()
        turn.typing_stop.set()
        try:
            async with asyncio.timeout(max(0.0, turn.deadline - time.monotonic())):
                outcome = await asyncio.shield(turn.outcome)
                if outcome is InterruptOutcome.ALREADY_FINISHED:
                    return await self._confirm_finished_turn(turn, deadline=turn.deadline)
                return outcome
        except TimeoutError:
            if not turn.outcome.done():
                turn.outcome.set_result(InterruptOutcome.FAILED)
            _logger.warning("antigravity native interrupt: RPC did not confirm IDLE in time")
            return InterruptOutcome.FAILED

    async def _confirm_finished_turn(
        self, turn: _TurnInterrupt | None, *, deadline: float | None = None
    ) -> InterruptOutcome:
        """Confirm readable idle without mistaking a newer turn for this one."""
        generation = self._turn_generation
        deliveries = self._deliveries
        if turn is not None and turn.generation != generation:
            return InterruptOutcome.FAILED
        read_deadline = time.monotonic() + _STOP_STATUS_READ_TIMEOUT_S
        if deadline is not None:
            read_deadline = min(read_deadline, deadline)
        try:
            status = await _read_within(
                read_deadline, self._read_agy_run_status, stopping=True, deadline=read_deadline
            )
        except _ReadOutlastedBudget:
            return InterruptOutcome.FAILED
        if (
            self._turn_generation != generation
            or self._deliveries != deliveries
            or self._send_lock.locked()
            or (self._turn_interrupt is not None and self._turn_interrupt is not turn)
        ):
            return InterruptOutcome.FAILED
        if status is None or status.running or status.running_root_id is not None:
            return InterruptOutcome.FAILED
        return InterruptOutcome.ALREADY_FINISHED

    async def _stop_agy_turn(self, turn: _TurnInterrupt) -> str | None:
        """Return the cancelled root, an empty string for natural idle, or None."""
        deadline = turn.deadline
        if deadline is None or time.monotonic() >= deadline:
            return None
        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                async with self._send_lock:
                    worker = asyncio.ensure_future(
                        asyncio.to_thread(
                            stop_running_agy_turn,
                            self._bridge_dir,
                            deadline=deadline,
                            expected_session_id=self._request_session_id,
                            expected_cascade_id=turn.running_cascade_id,
                            expected_input_at=turn.running_input_at,
                            not_before=turn.typed_at,
                            should_cancel=lambda: (
                                self._turn_interrupt is turn and not turn.outcome.done()
                            ),
                            wait_for_running=turn.running_cascade_id is None,
                            interrupted_at=turn.interrupted_at,
                        )
                    )
                    try:
                        stopped = await asyncio.shield(worker)
                    finally:
                        with contextlib.suppress(Exception):
                            await await_cleanup_task(worker)
        except TimeoutError:
            return None
        return stopped

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        """
        Deliver the latest web/mobile user message to the running agy over RPC.

        Resolves agy's conversation/cascade id (waiting briefly for the runner to
        mint it on the first turn), discovers the connect-RPC port, resolves the
        per-turn model, and delivers the message via ``SendUserCascadeMessage``
        (:func:`omnigent.harnesses.antigravity_native.rpc.send_user_cascade_message`), which
        agy records as a real ``USER_INPUT`` turn. The assistant reply is mirrored
        back by the RPC read driver, so once agy reports the turn finished
        (:meth:`_await_turn_end`) this yields a single :class:`TurnComplete` with no
        text (never a fabricated reply). On any failure it yields one
        :class:`ExecutorError`. A Stop (:meth:`interrupt_session`) yields
        :class:`TurnCancelled` only after agy confirms the cancellation.

        :param messages: Conversation history in executor message shape; the
            latest user message is delivered.
        :param tools: Tool schemas from Omnigent. Ignored; native agy owns its
            own tool surface.
        :param system_prompt: System prompt from the agent spec. Ignored; the
            native conversation was created by the wrapper.
        :param config: Per-turn executor config. Only ``reasoning_effort`` is
            read; it is validated against :data:`ANTIGRAVITY_EFFORTS` and an
            unsupported value surfaces as a non-retryable error. The validated
            effort is informational — agy's model selection determines the actual
            model + thinking budget on the agy side and cannot be overridden from
            this write path (see the module docstring).
        :returns: Async iterator yielding one terminal event.
        """
        del tools, system_prompt
        # The harness idle watchdog runs from here, so a slow delivery spends the wait budget.
        turn_began = time.monotonic()
        self._turn_generation += 1
        interrupt = _TurnInterrupt(generation=self._turn_generation)
        self._turn_interrupt = interrupt
        try:
            if config is not None:
                effort = (config.extra or {}).get("reasoning_effort")
                try:
                    validate_effort_or_llm_error(effort, "antigravity", ANTIGRAVITY_EFFORTS)
                except PermanentLLMError as exc:
                    yield ExecutorError(message=describe_exception(exc))
                    return
            text = _latest_user_text(messages, self._bridge_dir)
            if not text:
                yield ExecutorError(message="Antigravity native turn had no user text to send")
                return
            typed_at = datetime.now(UTC)
            interrupt.typed_at = typed_at
            try:
                outcome, delivery = await self._deliver(text, stop=interrupt.typing_stop)
            except AgyDeliveryStoppedWithDraftError as exc:
                if not interrupt.outcome.done():
                    interrupt.outcome.set_result(InterruptOutcome.FAILED)
                yield ExecutorError(
                    message=f"Antigravity native turn did not finish: {exc}",
                    preserve_session=True,
                    code="antigravity_native_draft_left",
                    title="Draft unsent — open Terminal to clear or send",
                    undelivered=False,
                )
                return
            except AgyDeliveryStoppedError:
                if not interrupt.outcome.done():
                    interrupt.outcome.set_result(InterruptOutcome.FAILED)
                yield ExecutorError(
                    message="Antigravity native turn did not finish: "
                    "agy did not start the submitted turn before the interrupt deadline",
                    preserve_session=True,
                    undelivered=True,
                )
                return
            except AgyDeliveryStoppedAfterSubmitError:
                # The submitted message may have started a turn; confirm its stop.
                outcome, delivery = None, self._deliveries
            if outcome is not None:
                yield outcome
                return
            yield await self._await_turn_end_unless_stopped(
                interrupt,
                typed_at,
                delivery=delivery,
                turn_began=turn_began,
                agy_command=agy_no_turn_command(text),
            )
        finally:
            interrupt.typing_stop.set()
            try:
                await await_joined(self._wait_for_delivery())
            finally:
                if not interrupt.outcome.done():
                    interrupt.outcome.set_result(InterruptOutcome.FAILED)
                if self._turn_interrupt is interrupt:
                    self._turn_interrupt = None

    async def _await_turn_end_unless_stopped(
        self,
        interrupt: _TurnInterrupt,
        typed_at: datetime,
        *,
        delivery: int,
        turn_began: float,
        agy_command: bool,
    ) -> ExecutorEvent:
        """
        Wait for agy to finish the turn, as :meth:`_await_turn_end`, until it is stopped.

        :param interrupt: Set when the turn is stopped.
        :param typed_at: When delivery began typing the turn into agy's TUI.
        :param delivery: Generation of the initiating delivery.
        :param turn_began: When ``run_turn`` began, on :func:`time.monotonic`.
        :param agy_command: Whether the message is one of agy's own commands.
        :returns: The turn's terminal event; :class:`TurnCancelled` once stopped.
        """
        observer = asyncio.ensure_future(
            self._await_turn_end(
                typed_at,
                interrupt,
                delivery=delivery,
                turn_began=turn_began,
                agy_command=agy_command,
            )
        )
        stopped = asyncio.ensure_future(interrupt.requested.wait())
        try:
            await asyncio.wait({observer, stopped}, return_when=asyncio.FIRST_COMPLETED)
            if not observer.done():
                # A read already in flight may establish that the turn finished on its own.
                # Do not let a stuck read consume the stop confirmation deadline.
                remaining = max(0.0, (interrupt.deadline or time.monotonic()) - time.monotonic())
                await asyncio.wait(
                    {observer}, timeout=min(_STOP_STATUS_READ_TIMEOUT_S, remaining / 4)
                )
            check_completion = observer.done()
            if not check_completion:
                confirmed = await self._stop_agy_turn(interrupt)
                if confirmed == "":
                    # Let the observer verify the normal completion and its planner outcome.
                    remaining = max(
                        0.0, (interrupt.deadline or time.monotonic()) - time.monotonic()
                    )
                    await asyncio.wait({observer}, timeout=remaining)
                    check_completion = True
                elif confirmed:
                    if not interrupt.outcome.done():
                        interrupt.outcome.set_result(InterruptOutcome.INTERRUPTED)
                    if interrupt.outcome.result() is InterruptOutcome.INTERRUPTED:
                        return TurnCancelled()
            if check_completion and observer.done() and not observer.cancelled():
                failure = observer.result()
                if not interrupt.outcome.done():
                    interrupt.outcome.set_result(
                        InterruptOutcome.FAILED
                        if isinstance(failure, ExecutorError)
                        else InterruptOutcome.ALREADY_FINISHED
                    )
                return failure if failure is not None else TurnComplete(response=None)
            if not interrupt.outcome.done():
                interrupt.outcome.set_result(InterruptOutcome.FAILED)
            return ExecutorError(
                message=(
                    "Antigravity native turn did not finish: "
                    "agy did not confirm the interrupted turn IDLE"
                ),
                preserve_session=True,
            )
        finally:
            observer.cancel()
            stopped.cancel()

    async def _await_turn_end(
        self,
        typed_at: datetime,
        interrupt: _TurnInterrupt,
        *,
        delivery: int,
        turn_began: float,
        agy_command: bool,
    ) -> ExecutorError | TurnCancelled | None:
        """
        Wait until agy's own run status shows the delivered turn has finished.

        The turn has started once agy records user input at or after *typed_at*,
        while running or idle (a turn that ran between two reads). A run of earlier
        input does not start it: the message may be queued behind that work, so the
        start timeout counts only from when agy is no longer busy with it. The turn
        has finished once agy then reports the cascade idle on consecutive reads,
        like the reader's idle backstop, and the turn's last planner step did not
        end in ERROR; one that did fails the turn. If the terminal exits first,
        only the reader's clean-completion record for the input confirms the turn.
        A turn still running when the wait budget ends is unconfirmed and fails,
        including while a read of agy is still outstanding.
        A permission prompt keeps the cascade running, and a steer being typed holds
        the turn open. Once typed, a steer keeps holding it until agy's status
        records input at or after it. A steer agy leaves unrecorded for
        :data:`_TURN_START_TIMEOUT_S` while idle fails the turn as unconfirmed rather
        than completing it on the input before it.
        While the status cannot be read, the reader's completion record confirms
        the turn only for its own input: not while a steer is being typed, and once
        a steer was typed, only for input at or after that steer.

        One of agy's own commands, such as ``/clear``, never starts a turn. It is done
        after :data:`_NO_TURN_QUIET_READS` reads that show no turn, both in agy's
        status and on its screen, where a panel or picker such as ``/model``'s may
        replace the input box. Any other message keeps the start timeout.

        :param typed_at: When delivery began typing the turn into agy's TUI.
        :param delivery: Generation of the initiating delivery.
        :param turn_began: When ``run_turn`` began, on :func:`time.monotonic`.
        :param agy_command: Whether the message is one of agy's own commands.
        :returns: ``None`` once agy finished the turn, or the error to report. It
            keeps the session, because agy may still be working or can continue.
        """
        began = time.monotonic()
        budget_s = _turn_wait_budget_s()
        last_read = began
        started = False
        expected_input_at: datetime | None = None
        expected_cascade_id: str | None = None
        idle_reads = 0
        quiet_reads = 0
        start_clock = began
        # Since when agy, idle, has not recorded the latest delivered steer.
        steer_clock: float | None = None
        outcome_unread_since: float | None = None

        def unfinished(reason: str) -> ExecutorError:
            # agy may still be working, so keep the executor and its session.
            return ExecutorError(
                message=f"Antigravity native turn did not finish: {reason}",
                preserve_session=True,
            )

        def budget_spent() -> ExecutorError:
            if not started:
                return unfinished(f"agy did not start a turn within {budget_s:.0f}s")
            _logger.warning(
                "antigravity native turn still running after %.0fs; completion is unconfirmed",
                budget_s,
            )
            return unfinished(f"agy's turn was still running after {budget_s:.0f}s")

        # One deadline bounds every read and sleep, so the wait ends before the watchdog.
        # A delivery that spent the whole budget still gets one short look at agy.
        deadline = max(turn_began + budget_s, began + _TURN_READ_GRACE_S)
        try:
            while True:
                status = await _read_within(deadline, self._read_agy_run_status)
                now = time.monotonic()
                if status is None:
                    completed_turn = await _read_within(
                        deadline, read_completed_agy_turn, self._bridge_dir
                    )
                    cascade_id = expected_cascade_id
                    if completed_turn is not None and cascade_id is None:
                        state = await _read_within(deadline, read_bridge_state, self._bridge_dir)
                        cascade_id = state.conversation_id if state is not None else None
                    # Check delivery after all reads so a steer that began meanwhile counts.
                    steered_at = (
                        self._last_delivery_typed_at if self._deliveries != delivery else None
                    )
                    if completed_turn is not None and not self._send_lock.locked():
                        completed_input_at = _parse_activity_timestamp(completed_turn[1])
                        if (
                            completed_turn[0] == cascade_id
                            and completed_input_at is not None
                            and completed_input_at >= typed_at
                            and (
                                expected_input_at is None
                                or completed_input_at >= expected_input_at
                            )
                            and (steered_at is None or completed_input_at >= steered_at)
                        ):
                            return None
                    # Without the reader's clean-completion record, an exit is not a success.
                    if not await _read_within(deadline, agy_terminal_alive, self._bridge_dir):
                        return unfinished("the agy terminal exited before agy finished the turn")
                    if now - last_read >= _TURN_UNREADABLE_TIMEOUT_S:
                        unreadable_s = _TURN_UNREADABLE_TIMEOUT_S
                        return unfinished(
                            f"agy's turn status could not be read for {unreadable_s:.0f}s"
                        )
                else:
                    last_read = now
                    if (
                        not interrupt.requested.is_set()
                        and status.running_root_id is not None
                        and status.running_root_input_at is not None
                        and status.running_root_input_at >= typed_at
                    ):
                        interrupt.running_cascade_id = status.running_root_id
                        interrupt.running_input_at = status.running_root_input_at
                    # agy recorded this message, not only the input before it.
                    acknowledged = (
                        status.user_input_at is not None and status.user_input_at >= typed_at
                    )
                    if (
                        acknowledged
                        and status.user_input_at is not None
                        and (
                            expected_input_at is None or status.user_input_at >= expected_input_at
                        )
                    ):
                        expected_input_at = status.user_input_at
                        expected_cascade_id = status.cascade_id
                    # A delivered steer agy has not recorded yet would be lost to an
                    # idle read of the input before it, so it holds the turn open.
                    steer_unseen = (
                        self._deliveries != delivery
                        and self._last_delivery_typed_at is not None
                        and (
                            status.user_input_at is None
                            or status.user_input_at < self._last_delivery_typed_at
                        )
                    )
                    if not steer_unseen:
                        steer_clock = None
                    elif self._send_lock.locked() or status.running:
                        # Still typing it, or agy is busy and may record it once done.
                        steer_clock = now
                    elif steer_clock is None:
                        steer_clock = self._last_delivery_began
                    if steer_clock is not None and now - steer_clock >= _TURN_START_TIMEOUT_S:
                        return unfinished(
                            "agy did not record the steered message within "
                            f"{_TURN_START_TIMEOUT_S:.0f}s"
                        )
                    started = started or acknowledged
                    if status.running and not started:
                        # Still running earlier input; the message may wait behind it.
                        start_clock = now
                    if self._send_lock.locked() or status.running:
                        idle_reads = 0
                    else:
                        idle_reads = idle_reads + 1 if started and not steer_unseen else 0
                    if idle_reads >= _QUIESCENT_TICKS_TO_CLOSE:
                        candidate_deliveries = self._deliveries
                        steps = await _read_within(
                            deadline, self._read_agy_steps, status.cascade_id
                        )
                        if self._send_lock.locked() or self._deliveries != candidate_deliveries:
                            # The outcome may predate a steer delivered during the read.
                            idle_reads = 0
                            outcome_unread_since = None
                        elif steps is not None:
                            if _turn_cancelled(steps):
                                return TurnCancelled()
                            error = _turn_error(steps)
                            if error is None:
                                return None
                            return ExecutorError(
                                message=f"Antigravity native turn failed: {error}",
                                preserve_session=True,
                            )
                        elif outcome_unread_since is None:
                            outcome_unread_since = now
                        elif now - outcome_unread_since >= _TURN_UNREADABLE_TIMEOUT_S:
                            unreadable_s = _TURN_UNREADABLE_TIMEOUT_S
                            return unfinished(
                                f"agy's turn outcome could not be read for {unreadable_s:.0f}s"
                            )
                if started or not agy_command or self._send_lock.locked():
                    quiet_reads = 0
                elif await _read_within(deadline, agy_turn_on_screen, self._bridge_dir) is False:
                    quiet_reads += 1
                    if quiet_reads >= _NO_TURN_QUIET_READS:
                        return None
                else:
                    quiet_reads = 0
                if not started and now - start_clock >= _TURN_START_TIMEOUT_S:
                    return unfinished(
                        f"agy did not start a turn within {_TURN_START_TIMEOUT_S:.0f}s"
                    )
                if now - turn_began >= budget_s:
                    return budget_spent()
                await asyncio.sleep(
                    max(0.0, min(_TURN_POLL_INTERVAL_S, deadline - time.monotonic()))
                )
        except _ReadOutlastedBudget:
            return budget_spent()

    def _read_agy_run_status(
        self, *, stopping: bool = False, deadline: float | None = None
    ) -> _AgyRunStatus | None:
        """
        Read agy's run status for the session's cascade over connect-RPC.

        :returns: The status, or ``None`` before agy has minted the cascade or
            when its port or summary cannot be read.
        """
        with self._status_target_lock:
            self._status_read_generation += 1
            generation = self._status_read_generation
            target = self._status_target
        state = read_bridge_state(self._bridge_dir)
        if state is None or is_placeholder_conversation_id(state.conversation_id):
            return None
        conversation_id = state.conversation_id
        if target is None or target[0] != conversation_id:
            if stopping:
                remaining = _STOP_STATUS_READ_TIMEOUT_S
                if deadline is not None:
                    remaining = min(remaining, deadline - time.monotonic())
                if remaining <= 0:
                    return None
                port = resolve_language_server_port(conversation_id, timeout_s=remaining)
            else:
                port = resolve_language_server_port(conversation_id)
            if port is None:
                return None
            discovered = (conversation_id, port)
            with self._status_target_lock:
                # Discovery can outlive its turn; don't replace a newer target.
                if generation == self._status_read_generation and self._status_target is target:
                    self._status_target = discovered
            target = discovered
        try:
            if stopping:
                remaining = _STOP_STATUS_READ_TIMEOUT_S
                if deadline is not None:
                    remaining = min(remaining, deadline - time.monotonic())
                if remaining <= 0:
                    return None
                body = get_all_cascade_trajectories(target[1], timeout_s=remaining)
            else:
                body = get_all_cascade_trajectories(target[1])
            summaries = body.get("trajectorySummaries")
        except (httpx.HTTPError, ValueError):
            # agy may have restarted, but an old read must not clear a newer target.
            with self._status_target_lock:
                if generation == self._status_read_generation and self._status_target is target:
                    self._status_target = None
            return None
        if not isinstance(summaries, dict):
            return None
        cascade_id = _typed_root_cascade(summaries) or conversation_id
        summary = summaries.get(cascade_id)
        if not isinstance(summary, dict):
            return None
        running_root_id = _running_root_cascade_id(summaries)
        running_summary = summaries.get(running_root_id) if running_root_id is not None else None
        running_input_at = (
            _parse_activity_timestamp(running_summary.get("lastUserInputTime"))
            if isinstance(running_summary, dict)
            else None
        )
        return _AgyRunStatus(
            running=not _cascade_is_idle(summaries, cascade_id),
            user_input_at=_parse_activity_timestamp(summary.get("lastUserInputTime")),
            cascade_id=cascade_id,
            running_root_id=running_root_id,
            running_root_input_at=running_input_at,
        )

    def _read_agy_steps(self, cascade_id: str) -> list[dict[str, object]] | None:
        """
        Read the steps of a cascade from the agy whose status was last read.

        :param cascade_id: The cascade to read, from its run status.
        :returns: The steps, or ``None`` when they cannot be read.
        """
        with self._status_target_lock:
            target = self._status_target
        if target is None:
            return None
        try:
            return get_trajectory_steps(target[1], cascade_id)
        except (httpx.HTTPError, ValueError):
            return None

    async def _wait_for_delivery(self) -> None:
        """Wait for an in-flight delivery to release the terminal."""
        async with self._send_lock:
            pass

    async def _deliver(
        self, text: str, *, stop: threading.Event, records_input: bool = True
    ) -> tuple[ExecutorError | None, int]:
        """
        Deliver one message to agy by typing it into the agy TUI.

        Shared by :meth:`run_turn` (initiating message) and
        :meth:`enqueue_session_message` (mid-turn steering). The turn is injected
        into the agy TUI pane over tmux (bracketed paste + Enter, or Alt+M mid-turn — see
        :func:`omnigent.harnesses.antigravity_native.bridge.inject_user_message_via_tui`)
        rather than delivered over headless ``SendUserCascadeMessage`` RPC.

        Typing into the TUI is what gives antigravity-native true parity with
        claude/codex native (#1156/#1158): the turn renders in the agy TUI AND
        lands on the SAME cascade the TUI displays, so the read driver mirrors a
        single, unified conversation in both directions. The headless RPC path,
        by contrast, delivered onto a separate ``StartCascade`` cascade the TUI
        never showed — splitting the TUI and the web mirror into two cascades
        (the agy TUI never echoed web turns; TUI-typed turns never mirrored).
        agy records a TUI-typed turn as a real ``CORTEX_STEP_TYPE_USER_INPUT``
        step, exactly what the read driver keys on; the careful inject
        (empty-box check + bracketed paste + footer-verified submit) handles the
        attended-TUI race. RPC remains the read/control transport
        (``StreamAgentStateUpdates`` / ``GetAllCascadeTrajectories`` /
        ``CancelCascadeInvocation`` / ``HandleCascadeUserInteraction``).

        Unlike the RPC path, this needs no cascade id, port, or per-turn model
        resolution up front: the TUI owns its cascade and its selected model, and
        agy mints the cascade on the first typed turn (which the read driver then
        discovers/binds — see :mod:`omnigent.harnesses.antigravity_native.reader`).

        :param text: User message text to deliver.
        :param records_input: Whether agy records the message as user input; one of
            agy's own commands, such as ``/clear``, does not, so a turn's wait does not
            expect agy to record it.
        :returns: The delivery error, if any, and its generation. The error is
            ``undelivered`` when nothing was submitted, so the server settles it now.
        """
        fence_deadline = time.monotonic() + _CANCEL_FENCE_TIMEOUT_S
        try:
            async with asyncio.timeout_at(fence_deadline):
                await self._send_lock.acquire()
        except TimeoutError:
            return (
                ExecutorError(
                    message="Could not deliver the turn: agy cancellation is still pending",
                    undelivered=True,
                ),
                self._deliveries,
            )
        try:
            if not records_input:
                return await self._type_into_agy(
                    text, stop=stop, fence_deadline=fence_deadline
                ), self._deliveries
            previous = (self._deliveries, self._last_delivery_typed_at, self._last_delivery_began)
            self._deliveries += 1
            self._last_delivery_typed_at = datetime.now(UTC)
            self._last_delivery_began = time.monotonic()
            try:
                failure = await self._type_into_agy(text, stop=stop, fence_deadline=fence_deadline)
            except AgyDeliveryStoppedError:
                self._deliveries, self._last_delivery_typed_at, self._last_delivery_began = (
                    previous
                )
                raise
            if failure is not None and failure.undelivered:
                # agy cannot have recorded it, so the input agy may have still identifies the turn.
                self._deliveries, self._last_delivery_typed_at, self._last_delivery_began = (
                    previous
                )
            return failure, self._deliveries
        finally:
            self._send_lock.release()

    async def _type_into_agy(
        self, text: str, *, stop: threading.Event, fence_deadline: float
    ) -> ExecutorError | None:
        """
        Type one message into agy's TUI while :meth:`_deliver` holds the send lock.

        :param text: User message text to deliver.
        :returns: ``None`` on success, or the delivery error; it is ``undelivered``
            when nothing was submitted.
        """
        # The runner seeds bridge state before launching the terminal, so a
        # missing file means broken wiring (not a first turn) and is surfaced
        # as such.
        state = await await_joined(asyncio.to_thread(read_bridge_state, self._bridge_dir))
        if state is None:
            return ExecutorError(
                message="Antigravity native bridge state is missing", undelivered=True
            )
        if not _session_is_active(state.session_id, self._request_session_id):
            return ExecutorError(
                message="Antigravity native session is no longer active", undelivered=True
            )
        if stop.is_set():
            raise AgyDeliveryStoppedError("the turn was stopped before its message was sent")
        typing = asyncio.ensure_future(
            asyncio.to_thread(
                _inject_with_cancel_fence,
                self._bridge_dir,
                content=text,
                stop=stop,
                fence_deadline=fence_deadline,
            )
        )
        typing.add_done_callback(_settle_typing_outcome)
        try:
            await asyncio.shield(typing)
        except asyncio.CancelledError:
            stop.set()
            raise
        except (AgyDeliveryStoppedError, AgyDeliveryStoppedAfterSubmitError):
            raise
        except RuntimeError as exc:
            # The TUI pane is gone / never advertised / the submit never
            # started a turn. Surface it so the UI can prompt a restart
            # rather than reporting a fake success the mirror never fills.
            existing_draft = isinstance(exc, AgyExistingDraftError)
            return ExecutorError(
                message=f"Could not deliver the turn to the agy TUI: {exc}",
                code="antigravity_native_draft_left" if existing_draft else None,
                title="Earlier draft — open Terminal to clear or send" if existing_draft else None,
                undelivered=isinstance(exc, AgyMessageNotSentError),
            )
        finally:
            with contextlib.suppress(Exception):
                await await_cleanup_task(typing)
        _logger.info(
            "antigravity native delivered turn via TUI injection (session=%s)",
            state.session_id,
        )
        return None


def _inject_with_cancel_fence(
    bridge_dir: Path, *, content: str, stop: threading.Event, fence_deadline: float
) -> None:
    """Keep late cancellation RPCs from reaching a newly submitted input."""
    remaining = fence_deadline - time.monotonic()
    if remaining <= 0:
        raise AgyMessageNotSentError("agy cancellation is still pending")
    lock = agy_interrupt_lock(bridge_dir, timeout=remaining)
    try:
        lock.acquire()
    except (OSError, Timeout) as exc:
        raise AgyMessageNotSentError("agy cancellation is still pending") from exc
    try:
        if stop.is_set():
            raise AgyDeliveryStoppedError("the turn was stopped before its message was sent")
        inject_user_message_via_tui(bridge_dir, content=content, stop=stop)
    finally:
        lock.release()


def _settle_typing_outcome(typing: asyncio.Future[None]) -> None:
    """Retrieve a fenced worker's exception, including after repeated cancellation."""
    if typing.cancelled():
        return
    exc = typing.exception()
    if isinstance(exc, AgyDeliveryStoppedError | AgyDeliveryStoppedAfterSubmitError):
        _logger.info("antigravity native delivery stopped by an interrupt: %s", exc)


def _bridge_dir_from_env() -> Path:
    """
    Resolve the native Antigravity bridge directory from harness spawn env.

    :returns: Bridge directory path.
    :raises RuntimeError: If the env var is missing.
    """
    raw = os.environ.get(ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR, "").strip()
    if not raw:
        raise RuntimeError(f"{ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR} is required")
    return Path(raw)


def _request_session_id_from_env() -> str | None:
    """
    Resolve the Omnigent session id that requested this harness process.

    :returns: Omnigent session id, e.g. ``"conv_abc123"``, or ``None``.
    """
    raw = os.environ.get(ANTIGRAVITY_NATIVE_REQUEST_SESSION_ID_ENV_VAR, "").strip()
    return raw or None


def _session_is_active(session_id: str, request_session_id: str | None) -> bool:
    """
    Return whether this harness may deliver into the native conversation.

    :param session_id: Session id from bridge state.
    :param request_session_id: Session id from harness spawn env.
    :returns: ``True`` when delivery is allowed.
    """
    return request_session_id is None or request_session_id == session_id


def _latest_requested_model(steps: list[dict[str, object]]) -> str | None:
    """
    Return the model from the latest ``USER_INPUT`` step, echoing agy's choice.

    Tier-1 of the per-turn model resolution (design §10.4): scans the trajectory
    steps from newest to oldest for the most recent ``CORTEX_STEP_TYPE_USER_INPUT``
    step and returns its model enum. The live wire (agy 1.0.10) carries the enum
    as a STRING at ``userInput.userConfig.plannerConfig.planModel`` — the same
    field :func:`omnigent.harnesses.antigravity_native.rpc.send_user_cascade_message` sends
    as ``cascadeConfig.plannerConfig.planModel``. A TUI-origin step using the
    older ``requestedModel.model`` (dict) shape is supported as a fallback.
    Newest-first because a later ``/model`` switch must win over an earlier turn's
    model. Fails closed (``None``) on any missing/unexpected shape, so the caller
    falls back to the recommended catalog entry.

    :param steps: Trajectory steps as returned by
        :func:`omnigent.harnesses.antigravity_native.rpc.get_trajectory_steps`.
    :returns: The agy model enum string from the latest USER_INPUT step, or
        ``None`` when no USER_INPUT step carries one (e.g. a first turn).
    """
    for step in reversed(steps):
        if not isinstance(step, dict) or step.get("type") != _USER_INPUT_STEP_TYPE:
            continue
        plan_model = _dig(step, "userInput", "userConfig", "plannerConfig", "planModel")
        if isinstance(plan_model, str) and plan_model:
            return plan_model
        legacy = _dig(step, "userInput", "userConfig", "plannerConfig", "requestedModel", "model")
        if isinstance(legacy, str) and legacy:
            return legacy
    return None


def _recommended_model(catalog: dict[str, object]) -> str | None:
    """
    Return the ``recommended`` model enum from an agy model catalog.

    Tier-2 of the per-turn model resolution (design §10.4): picks the entry agy
    marks ``recommended`` from a ``GetAvailableModels`` catalog
    (``{"models": {<key>: {"model", "recommended", ...}}}``) so a first turn uses
    agy's own default. Fails closed (``None``) when no entry is recommended or the
    shape is unexpected, so the caller surfaces a clear error rather than guessing
    a model.

    :param catalog: The parsed ``GetAvailableModels`` response as returned by
        :func:`omnigent.harnesses.antigravity_native.rpc.get_available_models`.
    :returns: The agy model enum string of the recommended entry, or ``None``.
    """
    models = catalog.get("models")
    if not isinstance(models, dict):
        return None
    for entry in models.values():
        if not isinstance(entry, dict) or not entry.get("recommended"):
            continue
        model = entry.get("model")
        if isinstance(model, str) and model:
            return model
    return None


def _dig(obj: object, *keys: str) -> object:
    """
    Walk nested dicts by ``keys``, returning ``None`` on any missing/non-dict hop.

    A small typed accessor for the deeply-nested agy step shapes so the
    model-echo path stays readable without a ladder of ``isinstance`` checks.

    :param obj: The root object (expected to be a nested dict).
    :param keys: The ordered keys to traverse.
    :returns: The value at the nested path, or ``None`` if any intermediate value
        is missing or not a dict.
    """
    current = obj
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _latest_user_text(messages: list[Message], bridge_dir: Path) -> str:
    """
    Extract the latest user message's text from the executor message list.

    :param messages: Executor message list.
    :param bridge_dir: Bridge directory; image/file attachments are
        materialized underneath it and referenced by path.
    :returns: The user's text (string + content-block shapes flattened), or
        ``""`` when there is no user text to send.
    """
    for message in reversed(messages):
        if message.get("role") == "user":
            return _content_to_text(message.get("content"), bridge_dir)
    return ""


def _content_to_text(content: EnqueuedContent, bridge_dir: Path) -> str:
    """
    Flatten executor message content into plain text for the agy turn-send.

    The RPC turn text carries only text. A plain string passes through. A list
    of content blocks contributes every ``input_text`` / ``text`` block;
    ``input_image`` / ``input_file`` blocks carrying a base64 data URI are
    materialized to the bridge dir and referenced by absolute path
    (``[Attached: <path>]``) so agy can open them with its Read tool — otherwise
    web-UI attachments are silently dropped. Mirrors cursor-native.

    :param content: Message content — a string, a list of content blocks like
        ``{"type": "input_text", "text": "..."}``, or other.
    :param bridge_dir: Bridge directory; attachments are materialized underneath
        it and referenced by path.
    :returns: The flattened text, stripped of leading/trailing whitespace, or
        ``""`` when no text is present.
    """
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        from omnigent.inner.native_attachments import attachment_reference_line

        attachment_lines: list[str] = []
        text_parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type", "")
            if block_type in ("input_text", "text"):
                text = block.get("text")
                if isinstance(text, str) and text:
                    text_parts.append(text)
            elif block_type in ("input_image", "input_file"):
                attachment_lines.append(attachment_reference_line(block, bridge_dir))
        return "\n".join(attachment_lines + text_parts).strip()
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=True)
