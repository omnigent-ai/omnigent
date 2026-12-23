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
footer-verified submit) handles the attended-TUI race. RPC carries reads,
interactions, and interrupt control. The same path serves mid-turn steering;
interrupts use ``CancelCascadeInvocation`` and require an explicit IDLE result.

Because agy owns its own model loop and emits output via the read path, this
executor:

* does NOT stream (``supports_streaming() -> False``) — the read driver posts the
  assistant message;
* yields a single :class:`TurnComplete` with ``response=None`` once agy's own run
  status shows the turn finished, or at the wait budget, not when the text is typed
  (fabricating text here would double the read driver's mirrored message);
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
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx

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
from omnigent.harnesses.antigravity_native.interrupt import stop_running_agy_turn
from omnigent.harnesses.antigravity_native.reader import (
    _QUIESCENT_TICKS_TO_CLOSE,
    _cascade_is_idle,
    _parse_activity_timestamp,
    _running_root_cascade_id,
    _typed_root_cascade,
)
from omnigent.harnesses.antigravity_native.rpc import (
    get_all_cascade_trajectories,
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
# Confirm the RPC stop before the runner's nested interrupt request expires.
_INTERRUPT_CONFIRM_TIMEOUT_S = 2.5
# How long a status read may take once a stop is requested.
_STOP_STATUS_READ_TIMEOUT_S = 0.5


@dataclass
class _TurnInterrupt:
    """
    One turn's interrupt, so an overlapping later turn never takes it over.

    :param requested: Set by :meth:`AntigravityNativeExecutor.interrupt_session`.
    :param outcome: Resolved when the turn stops, completes, or fails.
    :param typing_stop: Set with *requested*, so a delivery still typing never submits.
    :param deadline: Stop confirmation deadline, on :func:`time.monotonic`.
    :param interrupted_at: UTC time at which Stop was requested.
    :param running_observed: Whether agy explicitly reported this turn RUNNING.
    :param cascade_id: Cascade id observed for this turn.
    :param rpc_port: Connect-RPC port already discovered for this turn.
    """

    requested: asyncio.Event = field(default_factory=asyncio.Event)
    typing_stop: threading.Event = field(default_factory=threading.Event)
    outcome: asyncio.Future[InterruptOutcome] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )
    deadline: float | None = None
    interrupted_at: str | None = None
    running_observed: bool = False
    cascade_id: str | None = None
    rpc_port: int | None = None
    user_input_at: datetime | None = None
    typed_at: datetime | None = None


@dataclass(frozen=True)
class _AgyRunStatus:
    """
    agy's own run status for the session's cascade, from its summary.

    :param running: ``False`` only when agy reports the cascade idle.
    :param user_input_at: When agy last recorded user input on the cascade.
    """

    running: bool
    user_input_at: datetime | None
    cascade_id: str


def _turn_wait_budget_s() -> float:
    """
    Return how long a turn may wait for agy, staying under the harness idle watchdog.

    :returns: Seconds, e.g. ``3000.0`` under the default one-hour watchdog.
    """
    from omnigent.runtime.harnesses import _scaffold

    watchdog_s = _scaffold._TURN_IDLE_TIMEOUT_S
    if watchdog_s <= 0:
        return _TURN_COMPLETION_TIMEOUT_S
    return max(0.0, min(_TURN_COMPLETION_TIMEOUT_S, watchdog_s - _IDLE_WATCHDOG_MARGIN_S))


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
        # The latest running turn's interrupt; None while no turn runs.
        self._turn_interrupt: _TurnInterrupt | None = None

    def supports_streaming(self) -> bool:
        """:returns: ``False`` — assistant output is emitted by the RPC read driver."""
        return False

    def supports_live_message_queue(self) -> bool:
        """:returns: ``True`` — a mid-turn web message is delivered over the same turn-send RPC."""
        return True

    def interrupt_requires_confirmation(self) -> bool:
        """The runner must not publish interruption until agy confirms RPC IDLE."""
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
            when there was no text to send, agy never got it, or the turn was stopped
            before its message was pasted into agy.
        :raises InjectionDeliveryAmbiguous: When delivery failed, or the turn was stopped,
            after a submit key, so agy may already hold the message and it must not be resent;
            or the turn was stopped after its message was pasted into agy's input box.
        """
        del session_key
        text = _content_to_text(content, self._bridge_dir)
        if not text:
            return False
        # A steer stops with the turn it steers, so a Stop never lets it reach agy.
        turn_interrupt = self._turn_interrupt
        stop = threading.Event() if turn_interrupt is None else turn_interrupt.typing_stop
        try:
            failure = await self._deliver(text, stop=stop)
        except AgyDeliveryStoppedWithDraftError as exc:
            # A re-run would be refused while this draft is still in agy's input box.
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

    async def interrupt_session(self, session_key: str) -> bool:
        """Return whether agy confirmed the turn is no longer running."""
        return await self.interrupt_session_outcome(session_key) is not InterruptOutcome.FAILED

    async def interrupt_session_outcome(self, session_key: str) -> InterruptOutcome:
        """Stop the turn or confirm that it had already finished on its own."""
        del session_key
        turn_interrupt = self._turn_interrupt
        if turn_interrupt is None:
            return await self._confirm_finished_turn(None)
        requested_deadline = time.monotonic() + _INTERRUPT_CONFIRM_TIMEOUT_S
        turn_interrupt.deadline = (
            requested_deadline
            if turn_interrupt.deadline is None
            else min(turn_interrupt.deadline, requested_deadline)
        )
        if turn_interrupt.interrupted_at is None:
            turn_interrupt.interrupted_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        turn_interrupt.requested.set()
        turn_interrupt.typing_stop.set()
        remaining = max(0.0, turn_interrupt.deadline - time.monotonic())
        try:
            async with asyncio.timeout(remaining):
                outcome = await asyncio.shield(turn_interrupt.outcome)
                if outcome is InterruptOutcome.ALREADY_FINISHED:
                    return await self._confirm_finished_turn(turn_interrupt)
                return outcome
        except TimeoutError:
            if not turn_interrupt.outcome.done():
                turn_interrupt.outcome.set_result(InterruptOutcome.FAILED)
            _logger.warning("antigravity native interrupt: RPC did not confirm IDLE in time")
            return InterruptOutcome.FAILED

    async def _confirm_finished_turn(
        self, turn_interrupt: _TurnInterrupt | None
    ) -> InterruptOutcome:
        """Confirm an ended turn is still idle without stopping a newer turn."""
        deadline = time.monotonic() + _STOP_STATUS_READ_TIMEOUT_S
        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                status = await asyncio.to_thread(
                    self._read_agy_run_status, stopping=True, deadline=deadline
                )
        except TimeoutError:
            return InterruptOutcome.FAILED
        if self._turn_interrupt is not None and self._turn_interrupt is not turn_interrupt:
            return InterruptOutcome.FAILED
        if status is None or status.running:
            return InterruptOutcome.FAILED
        return InterruptOutcome.ALREADY_FINISHED

    async def _stop_agy_turn(self, turn_interrupt: _TurnInterrupt) -> bool:
        """Cancel one cascade and wait for its RPC status to become explicitly IDLE."""
        deadline = turn_interrupt.deadline
        if deadline is None or time.monotonic() >= deadline:
            return False
        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                async with self._send_lock:
                    stopped_cascade_id = await asyncio.to_thread(
                        stop_running_agy_turn,
                        self._bridge_dir,
                        deadline=deadline,
                        expected_cascade_id=turn_interrupt.cascade_id,
                        expected_session_id=self._request_session_id,
                        expected_input_at=turn_interrupt.user_input_at,
                        not_before=turn_interrupt.typed_at,
                        should_cancel=lambda: (
                            self._turn_interrupt is turn_interrupt
                            and not turn_interrupt.outcome.done()
                        ),
                        port=turn_interrupt.rpc_port,
                        wait_for_running=not turn_interrupt.running_observed,
                        interrupted_at=turn_interrupt.interrupted_at,
                    )
        except TimeoutError:
            return False
        if stopped_cascade_id is None:
            _logger.warning("antigravity native interrupt: RPC did not confirm IDLE")
            return False
        _logger.info("antigravity native interrupt: RPC confirmed IDLE")
        return True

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
        :class:`ExecutorError`.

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
        turn_interrupt = _TurnInterrupt()
        self._turn_interrupt = turn_interrupt
        outcome: ExecutorError | None = None
        failure: str | None = None
        # Set only when a Stop ended delivery before anything reached agy's input box.
        stopped_before_paste = False
        stopped_with_draft = False
        try:
            typed_at = datetime.now(UTC)
            turn_interrupt.typed_at = typed_at
            try:
                outcome = await self._deliver(text, stop=turn_interrupt.typing_stop)
            except AgyDeliveryStoppedAfterSubmitError:
                # agy may hold the message, so the wait cancels it if it starts.
                outcome = None
            except AgyDeliveryStoppedWithDraftError:
                raise
            except AgyDeliveryStoppedError:
                stopped_before_paste = True
                raise
            if outcome is None:
                failure = await self._await_turn_end(
                    typed_at,
                    turn_interrupt,
                    turn_began=turn_began,
                    agy_command=agy_no_turn_command(text),
                )
                if failure is None and not turn_interrupt.outcome.done():
                    turn_interrupt.outcome.set_result(InterruptOutcome.ALREADY_FINISHED)
        except AgyDeliveryStoppedWithDraftError as exc:
            stopped_with_draft = True
            failure = str(exc)
            if not turn_interrupt.outcome.done():
                turn_interrupt.outcome.set_result(InterruptOutcome.FAILED)
        except AgyDeliveryStoppedError:
            # No running cascade appeared, so the requested stop was not confirmed.
            failure = "agy did not start the submitted turn before the interrupt deadline"
            if not turn_interrupt.outcome.done():
                turn_interrupt.outcome.set_result(InterruptOutcome.FAILED)
        finally:
            # A turn cancelled mid-delivery must not leave its message, or a steer, to be sent.
            turn_interrupt.typing_stop.set()
            try:
                # A concurrent steer must finish typing before this turn releases ownership.
                await await_joined(self._wait_for_delivery())
            finally:
                # An overlapping later turn may already have registered its own interrupt.
                if self._turn_interrupt is turn_interrupt:
                    self._turn_interrupt = None
                if not turn_interrupt.outcome.done():
                    turn_interrupt.outcome.set_result(InterruptOutcome.FAILED)
        if outcome is not None:
            yield outcome
        elif turn_interrupt.outcome.result() is InterruptOutcome.INTERRUPTED:
            yield TurnCancelled()
        elif failure is not None:
            # agy may still be working, so keep the executor and its session.
            yield ExecutorError(
                message=f"Antigravity native turn did not finish: {failure}",
                preserve_session=True,
                code="antigravity_native_draft_left" if stopped_with_draft else None,
                title=(
                    "Stopped before sending — open Terminal to clear or send"
                    if stopped_with_draft
                    else None
                ),
                # Nothing reached agy, so the server settles the message now.
                undelivered=stopped_before_paste,
            )
        else:
            yield TurnComplete(response=None)

    async def _await_turn_end(
        self,
        typed_at: datetime,
        turn_interrupt: _TurnInterrupt,
        *,
        turn_began: float,
        agy_command: bool,
    ) -> str | None:
        """
        Wait until agy's own run status shows the delivered turn has finished.

        The turn has started once agy reports it running, or records user input
        after *typed_at* (a turn that ran between two reads). It has finished once
        agy then reports the cascade idle on consecutive reads, like the reader's
        idle backstop. If the terminal exits after an idle reading, that observed
        completion is retained; an exit while the cascade is still running fails.
        A turn still running when the wait budget ends is unconfirmed and fails.
        A permission prompt keeps the cascade running, and a steer being typed holds
        the turn open. An interrupt waits for a RUNNING cascade before sending its RPC;
        the same deadline covers delayed start, cancellation, and IDLE confirmation.

        One of agy's own commands, such as ``/clear``, never starts a turn. It is done
        after :data:`_NO_TURN_QUIET_READS` reads that show no turn, both in agy's
        status and on its screen, where a panel or picker such as ``/model``'s may
        replace the input box. Any other message keeps the start timeout.

        :param typed_at: When delivery began typing the turn into agy's TUI.
        :param turn_interrupt: This turn's interrupt, whose stop runs at most once.
        :param turn_began: When ``run_turn`` began, on :func:`time.monotonic`.
        :param agy_command: Whether the message is one of agy's own commands.
        :returns: ``None`` once agy finished the turn or was stopped, or why the wait
            gave up.
        """
        began = time.monotonic()
        budget_s = _turn_wait_budget_s()
        last_read = began
        started = False
        expected_input_at: datetime | None = None
        idle_reads = 0
        quiet_reads = 0
        while True:
            status: _AgyRunStatus | None = None
            if not turn_interrupt.requested.is_set():
                read_task = asyncio.create_task(
                    asyncio.to_thread(
                        self._read_agy_run_status,
                        stopping=False,
                        deadline=turn_interrupt.deadline,
                    )
                )
                stop_task = asyncio.create_task(turn_interrupt.requested.wait())
                try:
                    done, _ = await asyncio.wait(
                        (read_task, stop_task), return_when=asyncio.FIRST_COMPLETED
                    )
                    if read_task in done or read_task.done():
                        status = await read_task
                    elif stop_task in done or turn_interrupt.requested.is_set():
                        try:
                            status = await asyncio.wait_for(
                                asyncio.shield(read_task), _STOP_STATUS_READ_TIMEOUT_S
                            )
                        except TimeoutError:
                            # Cancelling the await abandons the thread read; the generation
                            # guard prevents its late result from replacing a newer target.
                            read_task.cancel()
                finally:
                    for task in (read_task, stop_task):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(read_task, stop_task, return_exceptions=True)

            now = time.monotonic()
            if not turn_interrupt.requested.is_set() and status is None:
                completed_turn = await asyncio.to_thread(read_completed_agy_turn, self._bridge_dir)
                if completed_turn is not None:
                    completed_input_at = _parse_activity_timestamp(completed_turn[1])
                    matches_expected_input = (
                        completed_input_at == expected_input_at
                        if expected_input_at is not None
                        else completed_input_at is not None and completed_input_at >= typed_at
                    )
                    if matches_expected_input:
                        return None
                if not await asyncio.to_thread(agy_terminal_alive, self._bridge_dir):
                    if started and idle_reads:
                        return None
                    return "the agy terminal exited before agy finished the turn"
                if now - last_read >= _TURN_UNREADABLE_TIMEOUT_S:
                    unreadable_s = _TURN_UNREADABLE_TIMEOUT_S
                    return f"agy's turn status could not be read for {unreadable_s:.0f}s"
            elif status is not None:
                last_read = now
                if (
                    expected_input_at is None
                    and status.user_input_at is not None
                    and status.user_input_at >= typed_at
                ):
                    expected_input_at = status.user_input_at
                if status.running:
                    started = True
                    if status.user_input_at is not None and status.user_input_at >= typed_at:
                        turn_interrupt.running_observed = True
                        turn_interrupt.cascade_id = status.cascade_id
                        turn_interrupt.user_input_at = status.user_input_at
                    if self._status_target is not None:
                        turn_interrupt.rpc_port = self._status_target[1]
                    idle_reads = 0
                elif self._send_lock.locked():
                    idle_reads = 0
                else:
                    fresh_input = (
                        status.user_input_at is not None and status.user_input_at >= typed_at
                    )
                    started = started or fresh_input
                    if fresh_input:
                        turn_interrupt.cascade_id = status.cascade_id
                        if self._status_target is not None:
                            turn_interrupt.rpc_port = self._status_target[1]
                    idle_reads = idle_reads + 1 if started else 0
                    if turn_interrupt.requested.is_set():
                        if started:
                            return None
                    elif idle_reads >= _QUIESCENT_TICKS_TO_CLOSE:
                        return None
            if not turn_interrupt.requested.is_set():
                if started or not agy_command or self._send_lock.locked():
                    quiet_reads = 0
                elif await asyncio.to_thread(agy_turn_on_screen, self._bridge_dir) is False:
                    quiet_reads += 1
                    if quiet_reads >= _NO_TURN_QUIET_READS:
                        return None
                else:
                    quiet_reads = 0
                if not started and now - began >= _TURN_START_TIMEOUT_S:
                    return f"agy did not start a turn within {_TURN_START_TIMEOUT_S:.0f}s"
                if now - turn_began >= budget_s:
                    if not started:
                        return f"agy did not start a turn within {budget_s:.0f}s"
                    _logger.warning(
                        "antigravity native turn still running after %.0fs; "
                        "completion is unconfirmed",
                        budget_s,
                    )
                    return f"agy's turn was still running after {budget_s:.0f}s"
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(turn_interrupt.requested.wait(), _TURN_POLL_INTERVAL_S)
            if turn_interrupt.requested.is_set():
                stopped = await self._stop_agy_turn(turn_interrupt)
                if not turn_interrupt.outcome.done():
                    turn_interrupt.outcome.set_result(
                        InterruptOutcome.INTERRUPTED if stopped else InterruptOutcome.FAILED
                    )
                return None if stopped else "agy did not confirm the interrupted turn IDLE"

    def _read_agy_run_status(
        self, *, stopping: bool = False, deadline: float | None = None
    ) -> _AgyRunStatus | None:
        """
        Read agy's run status for the session's cascade over connect-RPC.

        :param stopping: Whether the turn is being stopped, which shortens each RPC read.
        :param deadline: Optional monotonic deadline shared by discovery and the status read.
        :returns: The status, or ``None`` before agy has minted the cascade or
            when its port or summary cannot be read.
        """
        with self._status_target_lock:
            self._status_read_generation += 1
            read_generation = self._status_read_generation
            status_target = self._status_target
        state = read_bridge_state(self._bridge_dir)
        if state is None or is_placeholder_conversation_id(state.conversation_id):
            return None
        conversation_id = state.conversation_id
        if status_target is None or status_target[0] != conversation_id:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            if stopping:
                remaining = (
                    _STOP_STATUS_READ_TIMEOUT_S
                    if remaining is None
                    else min(_STOP_STATUS_READ_TIMEOUT_S, remaining)
                )
            if remaining is not None and remaining <= 0:
                return None
            port = resolve_language_server_port(conversation_id, timeout_s=remaining)
            if port is None:
                return None
            status_target = (conversation_id, port)
            with self._status_target_lock:
                if read_generation == self._status_read_generation:
                    self._status_target = status_target
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        timeout_s = _STOP_STATUS_READ_TIMEOUT_S if stopping else None
        if remaining is not None:
            timeout_s = remaining if timeout_s is None else min(timeout_s, remaining)
        if timeout_s is not None and timeout_s <= 0:
            return None
        try:
            summaries = get_all_cascade_trajectories(status_target[1], timeout_s=timeout_s).get(
                "trajectorySummaries"
            )
        except (httpx.HTTPError, ValueError):
            # A late read cannot evict a target discovered by a newer status request.
            with self._status_target_lock:
                if (
                    read_generation == self._status_read_generation
                    and self._status_target == status_target
                ):
                    self._status_target = None
            return None
        if not isinstance(summaries, dict):
            return None
        cascade_id = (
            _running_root_cascade_id(summaries)
            or _typed_root_cascade(summaries)
            or conversation_id
        )
        summary = summaries.get(cascade_id)
        if not isinstance(summary, dict):
            return None
        return _AgyRunStatus(
            running=not _cascade_is_idle(summaries, cascade_id),
            user_input_at=_parse_activity_timestamp(summary.get("lastUserInputTime")),
            cascade_id=cascade_id,
        )

    async def _wait_for_delivery(self) -> None:
        """Wait for any in-flight delivery to release its terminal serialization."""
        async with self._send_lock:
            pass

    async def _deliver(self, text: str, *, stop: threading.Event) -> ExecutorError | None:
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
        ``HandleCascadeUserInteraction``).

        Unlike the RPC path, this needs no cascade id, port, or per-turn model
        resolution up front: the TUI owns its cascade and its selected model, and
        agy mints the cascade on the first typed turn (which the read driver then
        discovers/binds — see :mod:`omnigent.harnesses.antigravity_native.reader`).

        :param text: User message text to deliver.
        :param stop: Set when the turn is interrupted, so the message is not submitted. A
            cancelled delivery sets it too, and waits for the typing to stop.
        :returns: ``None`` on success, or the error when the turn could not be
            delivered to the TUI (e.g. the agy pane exited). It is ``undelivered``
            when nothing was submitted, so the server settles the message now.
        :raises AgyDeliveryStoppedError: When *stop* is set before the submit.
        :raises AgyDeliveryStoppedAfterSubmitError: When *stop* is set after it.
        """
        async with self._send_lock:
            # The runner seeds bridge state before launching the terminal, so a
            # missing file means broken wiring (not a first turn) and is surfaced
            # as such.
            state = await asyncio.to_thread(read_bridge_state, self._bridge_dir)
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
                    inject_user_message_via_tui, self._bridge_dir, content=text, stop=stop
                )
            )
            # A shield abandoned by a second cancel drops its retrieval hook, so settle here.
            typing.add_done_callback(_settle_typing_outcome)
            try:
                await asyncio.shield(typing)
            except asyncio.CancelledError:
                # Cancelling leaves the thread typing; hold the lock until its stop takes.
                stop.set()
                with contextlib.suppress(Exception):
                    await await_cleanup_task(typing)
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
                    title=(
                        "Earlier draft — open Terminal to clear or send"
                        if existing_draft
                        else None
                    ),
                    undelivered=isinstance(exc, AgyMessageNotSentError),
                )
            _logger.info(
                "antigravity native delivered turn via TUI injection (session=%s)",
                state.session_id,
            )
            return None


def _settle_typing_outcome(typing: asyncio.Future[None]) -> None:
    """
    Retrieve a finished delivery's exception so asyncio never logs it as unretrieved.

    A Stop that fences a delivery makes it raise a stopped error by design; that is logged
    as the expected "left unsent" outcome. Other errors are returned to the awaiting caller
    and are only marked retrieved here.
    """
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
