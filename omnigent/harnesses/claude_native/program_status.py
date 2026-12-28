"""Prefer live OSC 7501 state while preserving Claude's file fallback."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from omnigent.debug_logging import debug_event
from omnigent.harnesses.claude_native.status_file import SessionStatusPoller
from omnigent.terminals.program_status import (
    ProgramStatus,
    ProgramStatusReader,
    blocked_reason,
)

_logger = logging.getLogger(__name__)

# How long an error report may stand before its turn is failed without the
# StopFailure hook. Process startup and forwarding can delay its detailed error.
ERROR_HOOK_GRACE_S = 10.0
# OSC states that keep the session running; every other state reads as idle.
_RUNNING_STATES = frozenset({"working", "blocked"})


def _reports_failed_turn(report: ProgramStatus) -> bool:
    """Whether a report describes a turn that already ended in an error.

    Claude reports a turn that failed authentication as ``blocked`` with kind
    ``auth`` until the user signs in again, so that report is not work in progress.

    :param report: Current root report from the terminal's relay.
    :returns: ``True`` for an error report or an authentication block.
    """
    return report.state == "error" or (report.state == "blocked" and report.kind == "auth")


class ClaudeProgramStatusPoller:
    """Adapt one terminal's OSC snapshot to existing session-status callbacks."""

    def __init__(
        self,
        reader: ProgramStatusReader,
        fallback: SessionStatusPoller,
        on_status: Callable[[str, str | None], None],
        *,
        on_replay: Callable[[str, str | None], None] | None = None,
        omnigent_session_id: str | None = None,
        terminal_instance_id: str | None = None,
        terminal_launch_id: str | None = None,
        turn_is_active: Callable[[], bool] | None = None,
        turn_activity_epoch: Callable[[], int] | None = None,
        turn_starts: Callable[[], int] | None = None,
        on_failure: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        background_agents_after_turn: Callable[[], bool] | None = None,
    ) -> None:
        self._reader = reader
        self._fallback = fallback
        self._on_status = on_status
        self._on_replay = on_replay or on_status
        # Claude reports working for a background agent that outlives its turn.
        self._background_agents_after_turn = background_agents_after_turn
        self._holding_background_agents = False
        # Claude also reports working while a background shell outlives its turn.
        self._idle_with_shells = False
        # Runner turn starts counted before the file's last read other than ``shell``.
        self._turn_starts_before_shell: int | None = None
        self._omnigent_session_id = omnigent_session_id
        self._terminal_instance_id = terminal_instance_id
        self._terminal_launch_id = terminal_launch_id
        self._error_observed = False
        self._turn_is_active = turn_is_active
        self._turn_activity_epoch = turn_activity_epoch
        self._turn_starts = turn_starts
        self._on_failure = on_failure
        self._error_activity_epoch: int | None = None
        self._clock = clock
        self._last: ProgramStatus | None = None
        self._observation_version = 0
        self._error_report: ProgramStatus | None = None
        self._error_since: float | None = None
        self._error_failed = False
        self._using_osc = False
        self._retired = False
        self._resync_lock = threading.Lock()
        self._resync_requested = False

    @property
    def observation_version(self) -> int:
        """Include errors hidden from publication and changes in the fallback source."""
        return self._observation_version + self._fallback.observation_version

    @property
    def active(self) -> bool:
        """Whether OSC or the file owns status instead of pane activity."""
        if self._retired:
            return False
        active = self._reader.status is not None or self._fallback.active
        return active and not self._retired

    @property
    def blocked_on(self) -> str | None:
        """Current blocking reason for native input delivery."""
        if self._retired:
            return None
        report = self._reader.status
        if self._retired:
            return None
        return blocked_reason(report) if report is not None else self._fallback.blocked_on

    @property
    def holding_background_agents(self) -> bool:
        """Whether a working report reads as waiting on a turn's background agent."""
        if self._retired:
            return False
        if self._using_osc:
            return self._holding_background_agents
        return self._fallback.holding_background_agents

    @property
    def reports_idle(self) -> bool:
        """Whether the current report maps Claude to idle, so pane polling may back off."""
        if self._retired:
            return False
        report = self._reader.status
        if report is None:
            return self._fallback.reports_idle
        return report.state not in _RUNNING_STATES or (
            report.state == "working" and self._idle_with_shells
        )

    def tick(self) -> None:
        """Publish changed reports; never interpret silence as completion."""
        if self._retired:
            return
        with self._resync_lock:
            requested = self._resync_requested
            self._resync_requested = False
        report = self._reader.status
        if self._retired:
            return
        is_error = report is not None and _reports_failed_turn(report)
        # Resync must not turn a standing error into repeated observations.
        if is_error and not self._error_observed:
            _logger.info(
                "Claude program error observed; deferring failed status to StopFailure",
                extra=debug_event(
                    "claude_program_error_observed",
                    session_id=self._omnigent_session_id,
                    terminal_instance_id=self._terminal_instance_id,
                    terminal_launch_id=self._terminal_launch_id,
                    status_source="program_status",
                    status_publication="deferred_to_stop_failure",
                ),
            )
        self._error_observed = is_error
        if report is not None:
            self._using_osc = True
            turn_starts = self._turn_starts() if self._turn_starts is not None else 0
            # Only the file says ``shell`` once a turn ends with a background shell running.
            self._fallback.observe()
            holding = (
                report.state == "working"
                and self._background_agents_after_turn is not None
                and self._background_agents_after_turn()
            )
            ended_with_shells = self._turn_ended_with_shells(turn_starts)
            idle_with_shells = report.state == "working" and not holding and ended_with_shells
            changed = (
                report != self._last
                or holding != self._holding_background_agents
                or idle_with_shells != self._idle_with_shells
            )
            if changed:
                self._observation_version += 1
            if changed or requested:
                self._last = report
                self._holding_background_agents = holding
                self._idle_with_shells = idle_with_shells
                # The StopFailure hook owns the failed edge and carries the API
                # error text; an error report here would fail the turn first, bare.
                if not is_error:
                    working = report.state in _RUNNING_STATES and not idle_with_shells
                    status = "waiting" if holding else "running" if working else "idle"
                    publish = self._on_status if changed else self._on_replay
                    publish(status, blocked_reason(report))
            self._fail_if_hook_overdue(report)
        else:
            if self._last is not None:
                self._observation_version += 1
            if self._using_osc:
                self._fallback.resync()
            self._using_osc = False
            self._holding_background_agents = False
            self._idle_with_shells = False
            self._turn_starts_before_shell = None
            self._last = None
            self._fail_if_hook_overdue(None)
            self._fallback.tick()

    def _turn_ended_with_shells(self, turn_starts: int) -> bool:
        """Whether the file's ``shell`` read ended every turn the runner counts in flight.

        A ``shell`` read can predate a prompt sent since the file last read
        otherwise, so that turn runs until the file or its Stop hook ends it.

        :param turn_starts: Runner turn starts counted before this file read.
        """
        if not self._fallback.reports_background_shells:
            self._turn_starts_before_shell = turn_starts
            return False
        return (
            self._turn_is_active is None
            or not self._turn_is_active()
            or turn_starts == self._turn_starts_before_shell
        )

    def _fail_if_hook_overdue(self, report: ProgramStatus | None) -> None:
        """Fail an error turn whose StopFailure hook is overdue, once.

        The runner counts a turn in flight until a hook edge clears it, so an
        error report that stands past the grace means the hook was lost.
        """
        if (
            report is None
            or not _reports_failed_turn(report)
            or self._turn_is_active is None
            or not self._turn_is_active()
        ):
            self._error_report = None
            self._error_since = None
            self._error_activity_epoch = None
            self._error_failed = False
            return
        now = self._clock()
        epoch = self._turn_activity_epoch() if self._turn_activity_epoch is not None else None
        if (
            report != self._error_report
            or self._error_since is None
            or epoch != self._error_activity_epoch
        ):
            self._error_report = report
            self._error_since = now
            self._error_activity_epoch = epoch
            self._error_failed = False
        elif not self._error_failed and now - self._error_since >= ERROR_HOOK_GRACE_S:
            self._error_failed = True
            if self._on_failure is not None and report.message and report.message.strip():
                self._on_failure(report.message)
            else:
                self._on_status("failed", None)

    def resync(self) -> None:
        """Re-arm the next poll while retaining the native transition baseline."""
        with self._resync_lock:
            self._resync_requested = True
        self._fallback.resync()

    def retire(self) -> None:
        """Let terminal lifecycle handling own the outcome after process exit."""
        self._retired = True
        self._observation_version += 1
        self._fallback.retire()
