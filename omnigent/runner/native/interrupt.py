"""Native-harness interrupt / stop control for the runner app.

The runner receives ``interrupt`` and ``stop_session`` events on
``/v1/sessions/{id}/events`` and must forward them into the resident vendor
TUI/bridge for the session's native harness. The per-harness logic used to be
sixteen closures inside :mod:`omnigent.runner.app`; this module collapses them
onto one :class:`NativeInterruptRunner` so the dispatch is registry-driven.

Mirrors :class:`omnigent.runner.codex.goal.CodexGoalRunner`: app-scope state
(the AP client, resource registry, event publisher, sub-agent wake plumbing) is
injected at construction so the class stays out of the already-large app module
while preserving the exact behavior of the original closures.

The eight uniform interrupt harnesses and seven uniform stop harnesses differ
only by bridge module, control-function name, and error label; they collapse to
two parametrized methods driven by :data:`_UNIFORM_INTERRUPT` /
:data:`_UNIFORM_STOP`. claude interrupt (bridge-id resolution), codex interrupt
(MCP-startup + app-server ``turn/interrupt``), and opencode interrupt (native
``POST /api/session/{id}/interrupt``) keep dedicated methods; claude stop is likewise
special-cased and codex/pi alias stop to their interrupt handler.

Antigravity cancels the currently running root cascade over agy's connect-RPC and
returns success only after agy reports that cascade IDLE. In-process turns use the
same RPC through their executor; the runner returns an error when that stop cannot
be confirmed.
opencode-native interrupts through its server's ``POST /api/session/{id}/interrupt``
and aliases stop to interrupt.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

import httpx
from fastapi.responses import JSONResponse, Response

from omnigent.native.native_coding_agents import native_coding_agent_for_harness
from omnigent.runner.native.orchestration import (
    _SESSION_LABEL_LOOKUP_TIMEOUT_SECONDS,
    _cancel_auto_forwarder_task,
    _claude_native_bridge_id_for_session,
    _session_labels_or_none,
)
from omnigent.runner.resource_registry import (
    _STATUS_EMITTING_TERMINAL_ROLES,
    SessionResourceRegistry,
)

if TYPE_CHECKING:
    from pathlib import Path

    from omnigent.harness_plugins import NativeCodingAgent
    from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState


class SubagentDeliveryAck(Protocol):
    """Result of attempting to deliver a terminal sub-agent payload."""

    @property
    def delivered(self) -> bool:
        raise NotImplementedError

    @property
    def entry(self) -> object | None:
        raise NotImplementedError

    @property
    def reason(self) -> str:
        raise NotImplementedError


class MarkSubagentTerminalAndWake(Protocol):
    """Mark a sub-agent work entry terminal and wake its parent."""

    def __call__(
        self,
        child_session_id: str,
        *,
        status: str,
        output: str | None,
        only_if_work_id: str | None = None,
        confirmed_cancellation: bool = False,
    ) -> SubagentDeliveryAck:
        raise NotImplementedError


class ClientSafeErrorDetail(Protocol):
    """Log an exception and return safe client-facing detail."""

    def __call__(self, exc: BaseException, *, context: str) -> str:
        raise NotImplementedError


class SubagentWorkIdForSession(Protocol):
    """Return the ``work_id`` of the dispatch currently registered for a child."""

    def __call__(self, conv_id: str) -> str | None:
        raise NotImplementedError


class CodexBridgeStateForSession(Protocol):
    """Resolve a Codex app-server bridge state and its directory for a session.

    Returns the state (or ``None``) together with the bridge directory it was
    read from, resolved from a single label lookup so a caller that then clears
    the turn or publishes against the directory acts on the same bridge.
    """

    async def __call__(
        self,
        conv_id: str,
        *,
        action: str,
        missing_state_log_level: int = logging.WARNING,
    ) -> tuple[CodexNativeBridgeState | None, Path]:
        raise NotImplementedError


@dataclass(frozen=True)
class _UniformInterrupt:
    """Descriptor for a uniform bridge-inject interrupt handler.

    :param module: The harness bridge module, e.g. ``"omnigent.harnesses.pi_native.bridge"``.
    :param inject_fn: The bridge control function name — ``"inject_interrupt"``
        for the TUI harnesses, ``"enqueue_interrupt"`` for pi.
    :param error_code: The structured error code returned on failure, e.g.
        ``"pi_native_interrupt_failed"``.
    :param context: The ``_client_safe_error_detail`` context label.
    :param error_types: Exception types the inject call may raise that map to a
        503 (pi raises ``OSError``; the TUI harnesses raise ``RuntimeError``).
    :param with_timeout: Whether the inject call takes a ``timeout_s=`` kwarg
        (the TUI harnesses do; pi's ``enqueue_interrupt`` does not).
    :param log_on_error: Whether to log a warning before the 503 — only pi's
        original handler did; the TUI handlers returned without logging.
    """

    module: str
    inject_fn: str
    error_code: str
    context: str
    error_types: tuple[type[BaseException], ...]
    with_timeout: bool
    log_on_error: bool = False


@dataclass(frozen=True)
class _UniformStop:
    """Descriptor for a uniform bridge-kill stop handler.

    :param module: The harness bridge module.
    :param error_code: The structured error code returned on failure.
    :param context: The ``_client_safe_error_detail`` context label.
    :param display_name: Human name for the delivery-not-confirmed warning.
    """

    module: str
    error_code: str
    context: str
    display_name: str


# The eight uniform interrupt harnesses (claude/codex are special-cased). pi uses
# enqueue_interrupt + OSError and no timeout; the rest inject_interrupt +
# RuntimeError + timeout_s.
_UNIFORM_INTERRUPT: dict[str, _UniformInterrupt] = {
    "pi": _UniformInterrupt(
        "omnigent.harnesses.pi_native.bridge",
        "enqueue_interrupt",
        "pi_native_interrupt_failed",
        "pi-native interrupt",
        (OSError,),
        False,
        log_on_error=True,
    ),
    "cursor": _UniformInterrupt(
        "omnigent.harnesses.cursor_native.bridge",
        "inject_interrupt",
        "cursor_native_interrupt_failed",
        "cursor-native interrupt",
        (RuntimeError,),
        True,
    ),
    "goose": _UniformInterrupt(
        "omnigent.harnesses.goose_native.bridge",
        "inject_interrupt",
        "goose_native_interrupt_failed",
        "goose-native interrupt",
        (RuntimeError,),
        True,
    ),
    "kiro": _UniformInterrupt(
        "omnigent.harnesses.kiro_native.bridge",
        "inject_interrupt",
        "kiro_native_interrupt_failed",
        "kiro-native interrupt",
        (RuntimeError,),
        True,
    ),
    "kimi": _UniformInterrupt(
        "omnigent.harnesses.kimi_native.bridge",
        "inject_interrupt",
        "kimi_native_interrupt_failed",
        "kimi-native interrupt",
        (RuntimeError,),
        True,
    ),
    "hermes": _UniformInterrupt(
        "omnigent.harnesses.hermes_native.bridge",
        "inject_interrupt",
        "hermes_native_interrupt_failed",
        "hermes-native interrupt",
        (RuntimeError,),
        True,
    ),
    "qwen": _UniformInterrupt(
        "omnigent.harnesses.qwen_native.bridge",
        "inject_interrupt",
        "qwen_native_interrupt_failed",
        "qwen-native interrupt",
        (RuntimeError,),
        True,
    ),
    "devin": _UniformInterrupt(
        "omnigent.harnesses.devin_native.bridge",
        "inject_interrupt",
        "devin_native_interrupt_failed",
        "devin-native interrupt",
        (RuntimeError,),
        True,
    ),
}

# The seven uniform stop harnesses (claude has a special stop; codex/pi have no
# distinct stop — they route to interrupt, handled in ``stop``).
_UNIFORM_STOP: dict[str, _UniformStop] = {
    "cursor": _UniformStop(
        "omnigent.harnesses.cursor_native.bridge",
        "cursor_native_stop_failed",
        "cursor-native stop",
        "Cursor",
    ),
    "goose": _UniformStop(
        "omnigent.harnesses.goose_native.bridge",
        "goose_native_stop_failed",
        "goose-native stop",
        "Goose",
    ),
    "kiro": _UniformStop(
        "omnigent.harnesses.kiro_native.bridge",
        "kiro_native_stop_failed",
        "kiro-native stop",
        "Kiro",
    ),
    "kimi": _UniformStop(
        "omnigent.harnesses.kimi_native.bridge",
        "kimi_native_stop_failed",
        "kimi-native stop",
        "Kimi",
    ),
    "hermes": _UniformStop(
        "omnigent.harnesses.hermes_native.bridge",
        "hermes_native_stop_failed",
        "hermes-native stop",
        "Hermes",
    ),
    "qwen": _UniformStop(
        "omnigent.harnesses.qwen_native.bridge",
        "qwen_native_stop_failed",
        "qwen-native stop",
        "Qwen",
    ),
    "devin": _UniformStop(
        "omnigent.harnesses.devin_native.bridge",
        "devin_native_stop_failed",
        "devin-native stop",
        "Devin",
    ),
}


def native_agent_for_cancel(wrapper_label: str | None) -> NativeCodingAgent | None:
    """Resolve a native agent from a session wrapper or sub-agent wrapper label.

    :param wrapper_label: ``omnigent.wrapper`` value, e.g. ``"goose-native-ui"``
        or ``"claude-code-native-ui-subagent"``.
    :returns: The matching :class:`~omnigent.harness_plugins.NativeCodingAgent`,
        or ``None`` when the label is missing or not native.
    """
    from omnigent.native.native_coding_agents import (
        NATIVE_CODING_AGENTS,
        native_coding_agent_for_wrapper_label,
    )

    agent = native_coding_agent_for_wrapper_label(wrapper_label)
    if agent is not None:
        return agent
    if not wrapper_label:
        return None
    for candidate in NATIVE_CODING_AGENTS:
        if candidate.subagent_wrapper_label == wrapper_label:
            return candidate
    return None


def native_cancel_capability(wrapper_label: str | None) -> str:
    """Classify a child's wrapper for parent-side ``sys_cancel_task`` routing.

    Mirrors :meth:`NativeInterruptRunner.stop` instead of comparing one Claude
    wrapper label:

    * ``"stop"`` — Claude's dedicated stop, or a key in :data:`_UNIFORM_STOP`
    * ``"best_effort"`` — remaining native agents (Codex/Pi/OpenCode alias
      stop to interrupt; Antigravity has no stop handler)
    * ``"inprocess"`` — no native agent for this label

    :param wrapper_label: The work entry's ``omnigent.wrapper`` value.
    :returns: One of ``"stop"``, ``"best_effort"``, or ``"inprocess"``.
    """
    agent = native_agent_for_cancel(wrapper_label)
    if agent is None:
        return "inprocess"
    if agent.key == "claude" or agent.key in _UNIFORM_STOP:
        return "stop"
    return "best_effort"


# How long an unresolved interrupt may wait for the harness's own terminal
# edge before the dispatch is reported ``cancelled`` to the parent anyway.
# An interrupted native agent usually aborts without firing any turn-end
# hook, so this timer is the liveness floor that keeps the parent from
# hanging; a confirmed completion that lands later still corrects the record.
_NATIVE_INTERRUPT_CANCEL_GRACE_S = 20.0
_CODEX_INTERRUPT_TIMEOUT_S = 5.0
# The server gives the runner 5s to confirm a native interrupt.
_ANTIGRAVITY_INTERRUPT_DEADLINE_S = 4.5
_CODEX_INTERRUPT_CLOSE_TIMEOUT_S = 1.0


class NativeInterruptRunner:
    """Forward interrupt / stop events into a session's native harness bridge."""

    def __init__(
        self,
        *,
        server_client: httpx.AsyncClient,
        resource_registry: SessionResourceRegistry,
        publish_event: Callable[[str, dict[str, object]], None],
        mark_subagent_terminal_and_wake: MarkSubagentTerminalAndWake,
        session_sub_agent_names: Mapping[str, str],
        codex_bridge_state_for_session: CodexBridgeStateForSession,
        client_safe_error_detail: ClientSafeErrorDetail,
        logger: logging.Logger,
        subagent_work_id_for_session: SubagentWorkIdForSession | None = None,
        has_live_turn: Callable[[str], bool] | None = None,
        turn_is_live: Callable[[str], bool] | None = None,
        cached_bridge_dir: Callable[[str], Path | None] | None = None,
    ) -> None:
        self._server_client = server_client
        self._resource_registry = resource_registry
        self._publish_event = publish_event
        self._mark_subagent_terminal_and_wake = mark_subagent_terminal_and_wake
        self._session_sub_agent_names = session_sub_agent_names
        self._codex_bridge_state_for_session = codex_bridge_state_for_session
        self._client_safe_error_detail = client_safe_error_detail
        self._logger = logger
        self._subagent_work_id_for_session = subagent_work_id_for_session
        # Whether the runner has an in-process turn for a session, e.g. a web message.
        self._has_live_turn = has_live_turn
        # Whether that turn is live yet; a message still being taken in is not.
        self._turn_is_live = turn_is_live
        # The bridge dir the runner already resolved for a session, if any.
        self._cached_bridge_dir = cached_bridge_dir
        # Sessions whose native interrupt was injected but whose turn outcome is
        # still unknown; resolved by the next terminal edge or the grace timer,
        # whichever lands first. The value is the ``work_id`` of the dispatch the
        # interrupt was raised for, so a delayed cancel never lands on a newer
        # send that reused the same child session.
        self._pending_interrupts: dict[str, str | None] = {}
        self._pending_interrupt_timers: dict[str, asyncio.TimerHandle] = {}
        # The newest in-flight OpenCode Stop per session; only it may change the pending record.
        self._opencode_stops: dict[str, object] = {}

    async def interrupt(self, harness_name: str | None, conv_id: str) -> Response | None:
        """Dispatch an interrupt to the harness's bridge.

        :returns: A response when this harness has an interrupt handler, else
            ``None`` so the caller falls through to the in-process turn cancel
            (antigravity, after its native stop).
        """
        agent = native_coding_agent_for_harness(harness_name)
        if agent is None:
            return None
        key = agent.key
        if key == "claude":
            return await self._claude_interrupt(conv_id)
        if key == "codex":
            return await self._codex_interrupt(conv_id)
        if key == "opencode":
            return await self._opencode_interrupt(conv_id)
        if key == "antigravity":
            if self._has_live_turn is not None and self._has_live_turn(conv_id):
                return self._declined_for_newer_message(conv_id)
            return await self._antigravity_interrupt(conv_id)
        spec = _UNIFORM_INTERRUPT.get(key)
        if spec is None:
            return None
        return await self._uniform_interrupt(spec, conv_id, terminal_role=agent.harness)

    async def stop(self, harness_name: str | None, conv_id: str) -> Response | None:
        """Dispatch a stop_session to the harness's bridge.

        codex/pi/opencode have no distinct stop — they route to their interrupt
        handler.

        :returns: A response when this harness has a stop handler, else ``None``
            so the caller falls through to the in-process turn cancel.
        """
        agent = native_coding_agent_for_harness(harness_name)
        if agent is None:
            return None
        key = agent.key
        if key == "claude":
            return await self._claude_stop(conv_id)
        if key in ("codex", "pi", "opencode"):
            return await self.interrupt(harness_name, conv_id)
        if key == "antigravity":
            if self._has_live_turn is not None and self._has_live_turn(conv_id):
                return self._declined_for_newer_message(conv_id)
            return await self._antigravity_stop(
                conv_id, deadline=time.monotonic() + _ANTIGRAVITY_INTERRUPT_DEADLINE_S
            )
        spec = _UNIFORM_STOP.get(key)
        if spec is None:
            return None
        return await self._uniform_stop(spec, conv_id)

    def _defer_parent_wake_after_native_interrupt(
        self, conv_id: str, *, start_grace_timer: bool = True
    ) -> None:
        """Record the interrupt instead of guessing a terminal status.

        Injecting an Escape does not confirm the agent stopped: it may abort
        mid-task or survive and finish. Reporting ``cancelled`` here locked the
        dispatch and discarded a genuine result that landed afterwards. The
        outcome is decided by whichever arrives first: the harness's terminal
        edge (``external_session_status``) or the grace timer.

        :param start_grace_timer: ``False`` leaves the timer to
            :meth:`_start_interrupt_grace_timer`, for a stop with more turns to interrupt.
        """
        # Capture the dispatch this interrupt is for so a delayed cancel can be
        # bound to it and never lands on a newer send that reused this session.
        work_id = (
            self._subagent_work_id_for_session(conv_id)
            if self._subagent_work_id_for_session is not None
            else None
        )
        # Deduplicate only within the SAME dispatch. A pending record left by an
        # earlier dispatch (e.g. one the launch reaper failed before its timer
        # fired) must not suppress a new dispatch's own record and timer — that
        # would leave the new dispatch with no cancellation fallback while the
        # stale timer rejects itself as superseded. Replace the stale record.
        if conv_id in self._pending_interrupts and self._pending_interrupts[conv_id] == work_id:
            return
        stale_timer = self._pending_interrupt_timers.pop(conv_id, None)
        if stale_timer is not None:
            stale_timer.cancel()
        self._pending_interrupts[conv_id] = work_id
        if start_grace_timer:
            self._start_interrupt_grace_timer(conv_id)

    def _start_interrupt_grace_timer(self, conv_id: str) -> None:
        """Arm the grace-timer cancel for *conv_id*'s still-pending interrupt."""
        if conv_id not in self._pending_interrupts or conv_id in self._pending_interrupt_timers:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._pending_interrupt_timers[conv_id] = loop.call_later(
            _NATIVE_INTERRUPT_CANCEL_GRACE_S,
            self._deliver_unconfirmed_interrupt_cancel,
            conv_id,
        )

    def take_pending_interrupt(self, conv_id: str) -> tuple[bool, str | None]:
        """Consume a recorded-but-unresolved interrupt for *conv_id*.

        :returns: ``(was_pending, work_id)`` — whether an interrupt was pending
            and the ``work_id`` it was raised for (``None`` when unknown). The
            caller now owns resolving that dispatch's terminal status, binding
            any cancel to ``work_id`` so it cannot settle a newer dispatch.
        """
        was_pending = conv_id in self._pending_interrupts
        work_id = self._pending_interrupts.pop(conv_id, None)
        timer = self._pending_interrupt_timers.pop(conv_id, None)
        if timer is not None:
            timer.cancel()
        return was_pending, work_id

    def resolve_pending_interrupt(
        self, conv_id: str, current_work_id: str | None
    ) -> tuple[bool, str | None]:
        """Consume a pending interrupt only when it belongs to the current dispatch.

        A pending interrupt records the ``work_id`` it was raised for. When an
        idle edge arrives for *conv_id*, it resolves that interrupt only if the
        dispatch now registered is the same one; otherwise the pending record is
        stale (its dispatch exited or was superseded by a new send that reused
        the child) and must NOT capture this idle — for a legacy harness that
        idle is the *new* dispatch's completion. The stale record is dropped and
        ``(False, None)`` returned so the caller processes the idle normally.

        :param conv_id: Session/conversation id, e.g. ``"conv_abc123"``.
        :param current_work_id: ``work_id`` of the dispatch now registered for
            *conv_id*, or ``None`` when none is tracked.
        :returns: ``(resolved, work_id)`` — ``resolved`` is ``True`` only when a
            pending interrupt for the current dispatch was consumed.
        """
        if conv_id not in self._pending_interrupts:
            return False, None
        pending_work_id = self._pending_interrupts.get(conv_id)
        if current_work_id is None or pending_work_id != current_work_id:
            # Stale (or unbindable) pending: drop it, but let the idle be
            # handled as the current dispatch's own outcome.
            self.clear_pending_interrupt(conv_id)
            return False, None
        self.take_pending_interrupt(conv_id)
        return True, pending_work_id

    def clear_pending_interrupt(self, conv_id: str) -> None:
        """Drop any recorded interrupt whose outcome another path resolved."""
        self.take_pending_interrupt(conv_id)

    def _deliver_unconfirmed_interrupt_cancel(self, conv_id: str) -> None:
        """Grace-timer fallback: no terminal edge followed the interrupt."""
        was_pending, work_id = self.take_pending_interrupt(conv_id)
        if not was_pending:
            return
        if work_id is None:
            # The interrupt was never bound to a dispatch (no work entry existed
            # when it fired — e.g. a runner restart hadn't recovered it yet).
            # Delivering ``cancelled`` now could settle a *newer* send that has
            # since reused this child session, permanently mislabeling it. Skip:
            # the restart recovery scan owns children with no live work entry.
            self._logger.info(
                "Native interrupt grace timer: no dispatch bound for session=%s; "
                "skipping cancel to avoid settling a reused dispatch",
                conv_id,
            )
            return
        delivery_ack = self._mark_subagent_terminal_and_wake(
            conv_id,
            status="cancelled",
            output=None,
            only_if_work_id=work_id,
        )
        if not delivery_ack.delivered and (
            delivery_ack.entry is not None or conv_id in self._session_sub_agent_names
        ):
            self._logger.warning(
                "Native interrupt: sub-agent delivery not confirmed; session=%s reason=%s",
                conv_id,
                delivery_ack.reason,
            )

    async def _teardown_session_terminals(self, conv_id: str) -> None:
        from omnigent.entities.session_resources import terminal_resource_id
        from omnigent.runner.tool_dispatch import _publish_terminal_deleted_event

        terminal_registry = self._resource_registry.terminal_registry
        if terminal_registry is None:
            return
        terminals = [
            (entry.terminal_name, entry.session_key)
            for entry in terminal_registry.list_for_conversation(conv_id)
        ]
        for terminal_name, session_key in terminals:
            terminal_id = terminal_resource_id(terminal_name, session_key)
            try:
                await self._resource_registry.close_terminal(conv_id, terminal_id)
            except (RuntimeError, OSError):
                self._logger.warning(
                    "Failed to close terminal %s for session %s during stop",
                    terminal_id,
                    conv_id,
                    exc_info=True,
                )
            _publish_terminal_deleted_event(
                conversation_id=conv_id,
                terminal_name=terminal_name,
                session_key=session_key,
                publish_event=self._publish_event,
            )

    async def _uniform_interrupt(
        self, spec: _UniformInterrupt, conv_id: str, *, terminal_role: str | None = None
    ) -> Response:
        module = importlib.import_module(spec.module)
        bridge_dir = module.bridge_dir_for_session_id(conv_id)
        inject = getattr(module, spec.inject_fn)
        try:
            if spec.with_timeout:
                await asyncio.to_thread(inject, bridge_dir, timeout_s=1.0)
            else:
                await asyncio.to_thread(inject, bridge_dir)
        except spec.error_types as exc:
            if spec.log_on_error:
                self._logger.warning(
                    "%s failed for session=%s", spec.context, conv_id, exc_info=True
                )
            return JSONResponse(
                status_code=503,
                content={
                    "error": spec.error_code,
                    "detail": self._client_safe_error_detail(exc, context=spec.context),
                },
            )
        # A harness excluded from PTY-derived status owns its own cancel edge: an
        # interrupt fires no lifecycle hook, so without this the web spins forever.
        # The ones still on the watcher get their idle from pane quiescence, which
        # is why publishing here would double it.
        if terminal_role is not None and terminal_role not in _STATUS_EMITTING_TERMINAL_ROLES:
            self._publish_event(conv_id, {"type": "session.status", "status": "idle"})
        # Cursor's stop hook owns the outcome; a timer-based cancellation
        # would discard a result that arrives after its grace window.
        if terminal_role != "cursor-native":
            self._defer_parent_wake_after_native_interrupt(conv_id)
        return Response(status_code=204)

    async def _uniform_stop(self, spec: _UniformStop, conv_id: str) -> Response:
        module = importlib.import_module(spec.module)
        try:
            await asyncio.to_thread(
                module.kill_session, module.bridge_dir_for_session_id(conv_id), timeout_s=1.0
            )
        except RuntimeError as exc:
            # 503 means the kill attempt failed — including a transient tmux
            # error against a still-running pane. This is not proof the pane
            # is already gone. Claude's genuine gone case is
            # ``TmuxSessionNotAdvertised`` and returns 204 from ``_claude_stop``.
            return JSONResponse(
                status_code=503,
                content={
                    "error": spec.error_code,
                    "detail": self._client_safe_error_detail(exc, context=spec.context),
                },
            )
        await self._teardown_session_terminals(conv_id)
        await _cancel_auto_forwarder_task(conv_id)
        self._publish_event(conv_id, {"type": "session.status", "status": "idle"})
        # The kill is confirmed, so this ``cancelled`` is truthful and settles
        # any interrupt still waiting on its outcome.
        self.clear_pending_interrupt(conv_id)
        delivery_ack = self._mark_subagent_terminal_and_wake(
            conv_id,
            status="cancelled",
            output=None,
            confirmed_cancellation=True,
        )
        if not delivery_ack.delivered and (
            delivery_ack.entry is not None or conv_id in self._session_sub_agent_names
        ):
            self._logger.warning(
                "%s-native stop succeeded but sub-agent delivery was "
                "not confirmed; session=%s reason=%s",
                spec.display_name,
                conv_id,
                delivery_ack.reason,
            )
        return Response(status_code=204)

    async def _claude_interrupt(self, conv_id: str) -> Response:
        from omnigent.harnesses.claude_native.bridge import (
            bridge_dir_for_bridge_id,
            inject_interrupt,
        )

        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=self._server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        try:
            await asyncio.to_thread(inject_interrupt, bridge_dir, timeout_s=1.0)
        except RuntimeError as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_interrupt_failed",
                    "detail": self._client_safe_error_detail(
                        exc, context="claude-native interrupt"
                    ),
                },
            )
        self._defer_parent_wake_after_native_interrupt(conv_id)
        return Response(status_code=204)

    async def _claude_stop(self, conv_id: str) -> Response:
        from omnigent.harnesses.claude_native.bridge import (
            TmuxSessionNotAdvertised,
            bridge_dir_for_bridge_id,
            kill_session,
        )

        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=self._server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        try:
            await asyncio.to_thread(kill_session, bridge_dir, timeout_s=1.0)
        except TmuxSessionNotAdvertised:
            self._logger.debug("claude-native stop: no live tmux for %s", conv_id)
        except RuntimeError as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_stop_failed",
                    "detail": self._client_safe_error_detail(exc, context="claude-native stop"),
                },
            )
        await self._teardown_session_terminals(conv_id)
        await _cancel_auto_forwarder_task(conv_id)
        self._publish_event(conv_id, {"type": "session.status", "status": "idle"})
        # The kill is confirmed, so this ``cancelled`` is truthful and settles
        # any interrupt still waiting on its outcome.
        self.clear_pending_interrupt(conv_id)
        delivery_ack = self._mark_subagent_terminal_and_wake(
            conv_id,
            status="cancelled",
            output=None,
            confirmed_cancellation=True,
        )
        if not delivery_ack.delivered and (
            delivery_ack.entry is not None or conv_id in self._session_sub_agent_names
        ):
            self._logger.warning(
                "Claude-native stop succeeded but sub-agent delivery was "
                "not confirmed; session=%s reason=%s",
                conv_id,
                delivery_ack.reason,
            )
        return Response(status_code=204)

    async def _codex_interrupt(self, conv_id: str) -> Response | None:
        """
        Interrupt the session's Codex turn, or hand a turn waiting for Codex to the caller.

        :param conv_id: Session whose turn to interrupt.
        :returns: The interrupt's response, or ``None`` when Codex runs no turn
            (after stopping any MCP startup), so the caller cancels an in-process
            turn still waiting to submit its message, or settles a Stop with no turn.
        """
        from omnigent.harnesses.codex_native.app_server import (
            CodexAppServerResponseError,
            client_for_transport,
            is_no_active_turn_error,
            is_stale_active_turn_error,
        )
        from omnigent.harnesses.codex_native.bridge import (
            cancel_pending_mcp_startup,
            clear_active_turn_id_if_matches,
            read_mcp_startup,
        )

        state, bridge_dir = await self._codex_bridge_state_for_session(conv_id, action="interrupt")
        if state is None:
            # A message held for Codex to start lives in the runner's turn, not in Codex.
            return None
        pending_mcp = cancel_pending_mcp_startup(bridge_dir)
        if state.active_turn_id is None and not pending_mcp:
            # Nothing to stop in Codex; a message not yet submitted is the runner's to cancel.
            self._logger.info(
                "Codex-native interrupt skipped for %s: no active turn or MCP startup.",
                conv_id,
            )
            return None
        if pending_mcp:
            self._logger.info(
                "Codex-native interrupt for %s cancels MCP startup: %s",
                conv_id,
                ", ".join(pending_mcp),
            )
            try:
                await self._server_client.post(
                    f"/v1/sessions/{conv_id}/events",
                    json={
                        "type": "external_mcp_startup",
                        "data": {"servers": read_mcp_startup(bridge_dir)},
                    },
                    timeout=10.0,
                )
            except Exception:  # the bridge flip already took effect locally.
                self._logger.warning(
                    "Failed to publish cancelled MCP startup for %s", conv_id, exc_info=True
                )

        codex_client = client_for_transport(
            state.socket_path,
            client_name="omnigent-codex-native-runner",
        )
        try:
            async with asyncio.timeout(_CODEX_INTERRUPT_TIMEOUT_S):
                await codex_client.connect()
                if pending_mcp:
                    try:
                        await codex_client.request(
                            "turn/interrupt",
                            {"threadId": state.thread_id, "turnId": ""},
                        )
                    except Exception:  # the local cancel already took effect.
                        self._logger.warning(
                            "Codex-native MCP startup interrupt failed for session=%s thread=%s",
                            conv_id,
                            state.thread_id,
                            exc_info=True,
                        )
                if state.active_turn_id is not None:
                    try:
                        await codex_client.request(
                            "turn/interrupt",
                            {
                                "threadId": state.thread_id,
                                "turnId": state.active_turn_id,
                            },
                        )
                    except CodexAppServerResponseError as exc:
                        if not is_stale_active_turn_error(exc):
                            raise

                        if is_no_active_turn_error(exc):
                            # The turn ended and no idle edge is coming. Clear it only
                            # if still recorded and publish idle under the bridge lock,
                            # so a turn starting mid-interrupt is not masked by this idle.
                            def _publish_idle() -> None:
                                # Runs under the bridge state lock: stay quick, do not
                                # touch bridge state, and never raise (the clear is done).
                                try:
                                    self._publish_event(
                                        conv_id, {"type": "session.status", "status": "idle"}
                                    )
                                    self._resource_registry.note_external_session_status(
                                        conv_id, "idle"
                                    )
                                except Exception:  # the clear already succeeded.
                                    self._logger.warning(
                                        "Codex-native idle publish failed for session=%s",
                                        conv_id,
                                        exc_info=True,
                                    )

                            cleared = clear_active_turn_id_if_matches(
                                bridge_dir, state.active_turn_id, on_cleared=_publish_idle
                            )
                            self._logger.info(
                                "Codex-native interrupt reconciled an already-ended turn "
                                "for session=%s thread=%s turn=%s cleared=%s: %s",
                                conv_id,
                                state.thread_id,
                                state.active_turn_id,
                                cleared,
                                exc.message,
                            )
                        else:
                            # A newer turn replaced the one we targeted and is still
                            # live, so leave its recorded id in place and publish no
                            # idle; the forwarder owns the newer turn's lifecycle.
                            self._logger.info(
                                "Codex-native interrupt targeted a superseded turn for "
                                "session=%s thread=%s turn=%s; a newer turn is live: %s",
                                conv_id,
                                state.thread_id,
                                state.active_turn_id,
                                exc.message,
                            )
                        # The targeted turn ended or was superseded, so skip the
                        # deferred parent-wake cancel. A dropped sub-agent completion
                        # can still leave its parent waiting; reconciled separately.
                        return Response(status_code=204)
        except Exception as exc:  # surface active-turn interrupt failures.
            if state.active_turn_id is None:
                # The MCP cancel already took effect locally; a held message is still the
                # runner's to cancel even when the app-server cannot be reached yet.
                self._logger.warning(
                    "Codex-native MCP startup interrupt failed for session=%s",
                    conv_id,
                    exc_info=True,
                )
                return None
            self._logger.warning(
                "Codex-native turn/interrupt failed for session=%s thread=%s turn=%s",
                conv_id,
                state.thread_id,
                state.active_turn_id,
                exc_info=True,
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_interrupt_failed",
                    "detail": self._client_safe_error_detail(
                        exc, context="codex-native interrupt"
                    ),
                },
            )
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    codex_client.close(), timeout=_CODEX_INTERRUPT_CLOSE_TIMEOUT_S
                )
        if state.active_turn_id is None:
            # Only MCP startup was stopped; a message not yet submitted is the runner's to cancel.
            return None
        self._defer_parent_wake_after_native_interrupt(conv_id)
        return Response(status_code=204)

    async def confirm_native_stop(
        self, harness_name: str | None, conv_id: str, *, began: float
    ) -> Response | None:
        """
        Check the native agent once the in-process cancel ended an interrupted turn.

        The harness's own stop can fail while the runner still cancels its turn, which
        would leave the agent running under a turn shown as stopped. The check fits in
        what is left of :data:`_ANTIGRAVITY_INTERRUPT_DEADLINE_S`.

        :param harness_name: The session's harness, e.g. ``"antigravity-native"``.
        :param conv_id: Session whose turn was interrupted.
        :param began: When the interrupt request arrived, on :func:`time.monotonic`.
        :returns: A 503 when the agent still runs the turn, else ``None``.
        """
        agent = native_coding_agent_for_harness(harness_name)
        if agent is None or agent.key != "antigravity":
            return None
        return await self._antigravity_stop(
            conv_id, deadline=began + _ANTIGRAVITY_INTERRUPT_DEADLINE_S
        )

    async def _antigravity_interrupt(self, conv_id: str) -> Response | None:
        """Stop a terminal-typed agy turn; an in-process turn uses its executor RPC."""
        return await self._antigravity_stop(
            conv_id, deadline=time.monotonic() + _ANTIGRAVITY_INTERRUPT_DEADLINE_S
        )

    def _declined_for_newer_message(self, conv_id: str) -> Response | None:
        """Leave a newly arriving turn to its in-process harness."""
        if self._turn_is_live is None or self._turn_is_live(conv_id):
            return None
        return JSONResponse(
            status_code=503,
            content={
                "error": "antigravity_native_interrupt_failed",
                "detail": "A new message was still arriving, so agy's turn was not stopped.",
            },
        )

    async def _antigravity_stop(
        self, conv_id: str, *, deadline: float | None = None
    ) -> Response | None:
        """Bound the entire lookup and RPC stop to the server's interrupt wait."""
        deadline = (
            deadline
            if deadline is not None
            else time.monotonic() + _ANTIGRAVITY_INTERRUPT_DEADLINE_S
        )
        try:
            async with asyncio.timeout_at(deadline):
                return await self._antigravity_stop_before_deadline(conv_id, deadline=deadline)
        except TimeoutError:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "antigravity_native_interrupt_failed",
                    "detail": "agy's turn was not confirmed stopped before the deadline.",
                },
            )

    async def _antigravity_stop_before_deadline(
        self, conv_id: str, *, deadline: float
    ) -> Response | None:
        """Stop this session's root cascade and require an explicit IDLE status."""
        interrupted_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        from omnigent.harnesses.antigravity_native.bridge import (
            ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY,
            bridge_dir_for_bridge_id,
            bridge_root,
            read_bridge_state,
        )
        from omnigent.harnesses.antigravity_native.interrupt import stop_running_agy_turn

        bridge_dir = None if self._cached_bridge_dir is None else self._cached_bridge_dir(conv_id)
        state = None
        if bridge_dir is not None and bridge_dir.parent == bridge_root():
            state = await asyncio.to_thread(read_bridge_state, bridge_dir)
        if state is None or state.session_id != conv_id:
            # A cached bridge falls back to the session id's when its own lookup failed.
            lookup_s = _SESSION_LABEL_LOOKUP_TIMEOUT_SECONDS
            if deadline is not None:
                lookup_s = min(lookup_s, deadline - time.monotonic())
            labels = (
                await _session_labels_or_none(
                    server_client=self._server_client, session_id=conv_id, timeout_s=lookup_s
                )
                if lookup_s > 0
                else None
            )
            if labels is None:
                # Typing into the session id's bridge could miss agy, and report it stopped.
                self._logger.warning(
                    "antigravity-native interrupt could not look up agy's bridge for session=%s",
                    conv_id,
                )
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "antigravity_native_interrupt_failed",
                        "detail": "Omnigent could not look up this session's agy terminal.",
                    },
                )
            bridge_dir = bridge_dir_for_bridge_id(
                labels.get(ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY) or conv_id
            )
            state = await asyncio.to_thread(read_bridge_state, bridge_dir)
        if bridge_dir is None or state is None or state.session_id != conv_id:
            self._logger.warning(
                "antigravity-native stop could not find this session's bridge: session=%s",
                conv_id,
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "antigravity_native_interrupt_failed",
                    "detail": "Omnigent could not look up this session's agy terminal.",
                },
            )
        if self._has_live_turn is not None and self._has_live_turn(conv_id):
            return self._declined_for_newer_message(conv_id)
        declined: list[bool] = []
        expected_conversation_id = state.conversation_id

        def _should_send() -> bool:
            current = read_bridge_state(bridge_dir)
            if (
                current is None
                or current.session_id != conv_id
                or current.conversation_id != expected_conversation_id
            ):
                return False
            if self._has_live_turn is not None and self._has_live_turn(conv_id):
                declined.append(True)
                return False
            return True

        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                # No in-process turn holds the session here (checked above), so nothing this
                # runner submitted is still waiting to start; an idle agy can confirm at once.
                worker = asyncio.create_task(
                    asyncio.to_thread(
                        stop_running_agy_turn,
                        bridge_dir,
                        deadline=deadline,
                        should_cancel=_should_send,
                        interrupted_at=interrupted_at,
                        wait_for_running=False,
                        idle_stop_confirmed=True,
                    )
                )

                def _observe_worker(task: asyncio.Task[str | None]) -> None:
                    if not task.cancelled():
                        error = task.exception()
                        if error is not None:
                            self._logger.warning(
                                "antigravity-native stop worker failed: %s", error
                            )

                worker.add_done_callback(_observe_worker)
                # The worker retains the bridge fence after the response deadline; executor
                # delivery uses the same fence, even when it lives in another process.
                stopped = await asyncio.shield(worker)
        except TimeoutError:
            stopped = None
        if declined:
            return self._declined_for_newer_message(conv_id)
        if stopped is None:
            self._logger.warning(
                "antigravity-native stop did not confirm IDLE for session=%s", conv_id
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "antigravity_native_interrupt_failed",
                    "detail": "agy's turn was not confirmed stopped before the deadline.",
                },
            )
        if not stopped:
            return Response(status_code=200)
        self._logger.info("antigravity native stop: RPC confirmed IDLE")
        return Response(status_code=204)

    def _finish_opencode_stop(
        self, conv_id: str, stop: object, *, interrupted: bool, stopped_every_root: bool
    ) -> None:
        """Arm or withdraw *stop*'s pending interrupt unless a newer Stop owns the outcome."""
        if self._opencode_stops.get(conv_id) is not stop:
            return
        del self._opencode_stops[conv_id]
        if stopped_every_root:
            self._start_interrupt_grace_timer(conv_id)
        elif interrupted:
            # A root that could not be stopped keeps the shared turn running; its end settles it.
            self.clear_pending_interrupt(conv_id)

    async def _opencode_interrupt(self, conv_id: str) -> Response | None:
        from omnigent.harnesses.opencode_native.app_server import client_for_state
        from omnigent.harnesses.opencode_native.bridge import (
            bridge_dir_for_bridge_id,
            read_bridge_state,
        )
        from omnigent.harnesses.opencode_native.client import OpenCodeClientError

        state = read_bridge_state(bridge_dir_for_bridge_id(conv_id))
        if state is None:
            # Bridge state absent (serve still starting, or a half-written file):
            # fall through so the in-process cancel covers the startup turn.
            self._logger.info(
                "OpenCode-native interrupt: no bridge state for %s; falling through.", conv_id
            )
            return None
        server_pid = getattr(state, "server_pid", None)
        client = (
            client_for_state(
                base_url=state.server_base_url,
                auth_secret=state.auth_secret,
                directory=state.workspace,
                server_pid=server_pid,
                server_start_id=getattr(state, "server_start_id", None),
            )
            if server_pid is not None
            else client_for_state(
                base_url=state.server_base_url,
                auth_secret=state.auth_secret,
                directory=state.workspace,
            )
        )
        failure: OpenCodeClientError | httpx.HTTPError | None = None
        missing: OpenCodeClientError | None = None
        interrupted = False
        stopped_every_root = False
        stop = object()
        self._opencode_stops[conv_id] = stop
        try:
            # Every mirrored root's turn shares the web turn, so Stop tries each of them.
            for root_session_id in dict.fromkeys(
                (state.opencode_session_id, *state.root_session_ids)
            ):
                try:
                    await client.interrupt(root_session_id)
                except (OpenCodeClientError, httpx.HTTPError) as exc:
                    # A deleted root has no turn left to stop.
                    if isinstance(exc, OpenCodeClientError) and exc.status_code == 404:
                        missing = exc
                        continue
                    self._logger.warning(
                        "OpenCode-native interrupt failed for session=%s opencode_session=%s",
                        conv_id,
                        root_session_id,
                        exc_info=True,
                    )
                    failure = exc
                    continue
                if not interrupted:
                    interrupted = True
                    # Record before trying the other roots: the forwarder publishes the idle
                    # edge from session.execution.interrupted, usually within milliseconds.
                    if self._opencode_stops.get(conv_id) is stop:
                        self._defer_parent_wake_after_native_interrupt(
                            conv_id, start_grace_timer=False
                        )
            if failure is None and not interrupted:
                failure = missing
            stopped_every_root = failure is None
        finally:
            self._finish_opencode_stop(
                conv_id, stop, interrupted=interrupted, stopped_every_root=stopped_every_root
            )
            with contextlib.suppress(Exception):
                await client.aclose()
        if stopped_every_root:
            return Response(status_code=204)
        return JSONResponse(
            status_code=503,
            content={
                "error": "opencode_native_interrupt_failed",
                "detail": self._client_safe_error_detail(
                    failure, context="opencode-native interrupt"
                ),
            },
        )
