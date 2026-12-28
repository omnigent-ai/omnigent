"""Confirm native Antigravity interruption through agy's connect-RPC."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from filelock import Timeout

from omnigent.harnesses.antigravity_native.bridge import (
    agy_interrupt_lock,
    clear_pending_agy_interrupt,
    is_placeholder_conversation_id,
    read_bridge_state,
    record_confirmed_agy_interrupt,
    record_pending_agy_interrupt,
)
from omnigent.harnesses.antigravity_native.reader import (
    _cascade_is_idle,
    _parse_activity_timestamp,
    _running_root_cascade_id,
    _typed_root_cascade,
)
from omnigent.harnesses.antigravity_native.rpc import (
    cancel_cascade_invocation,
    get_all_cascade_trajectories,
    resolve_language_server_port,
)

_CASCADE_RUN_STATUS_IDLE = "CASCADE_RUN_STATUS_IDLE"
_CASCADE_RUN_STATUS_RUNNING = "CASCADE_RUN_STATUS_RUNNING"
_STOP_POLL_INTERVAL_S = 0.1


def stop_running_agy_turn(
    bridge_dir: Path,
    *,
    deadline: float,
    expected_cascade_id: str | None = None,
    expected_session_id: str | None = None,
    expected_input_at: datetime | None = None,
    not_before: datetime | None = None,
    port: int | None = None,
    wait_for_running: bool = False,
    interrupted_at: str | None = None,
    should_cancel: Callable[[], bool] | None = None,
    idle_stop_confirmed: bool = False,
) -> str | None:
    """Return the cancelled cascade id, an empty string for already idle, or None on failure.

    A pending turn waits for a RUNNING cascade; idle or unreadable state alone
    cannot establish that a newly submitted turn was stopped. The lock prevents
    two concurrent callers from overwriting the reader's pending marker.

    :param idle_stop_confirmed: Caller knows no submitted turn is pending. One
        successful read showing no RUNNING root cascade, and this session's own
        cascade explicitly IDLE, then confirms the stop without a cancel. A read
        missing that IDLE entry is retried until the deadline.
    """
    if time.monotonic() >= deadline:
        return None
    interrupted_at = interrupted_at or datetime.now(UTC).isoformat()
    state = read_bridge_state(bridge_dir)
    if (
        state is None
        or not state.conversation_id.strip()
        or is_placeholder_conversation_id(state.conversation_id)
        or (expected_session_id is not None and state.session_id != expected_session_id)
    ):
        return None
    if expected_cascade_id is not None and not expected_cascade_id.strip():
        return None
    try:
        with agy_interrupt_lock(bridge_dir, timeout=0):
            return _stop_with_lock(
                bridge_dir,
                conversation_id=state.conversation_id,
                session_id=state.session_id,
                deadline=deadline,
                expected_cascade_id=expected_cascade_id,
                expected_input_at=expected_input_at,
                not_before=not_before,
                port=port,
                wait_for_running=wait_for_running,
                interrupted_at=interrupted_at,
                should_cancel=should_cancel,
                idle_stop_confirmed=idle_stop_confirmed,
            )
    except (OSError, Timeout):
        return None


def _stop_with_lock(
    bridge_dir: Path,
    *,
    conversation_id: str,
    session_id: str,
    deadline: float,
    expected_cascade_id: str | None,
    expected_input_at: datetime | None,
    not_before: datetime | None,
    port: int | None,
    wait_for_running: bool,
    interrupted_at: str,
    should_cancel: Callable[[], bool] | None,
    idle_stop_confirmed: bool,
) -> str | None:
    if port is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            port = resolve_language_server_port(conversation_id, timeout_s=remaining)
        except (httpx.HTTPError, ValueError):
            return None
    if port is None or not 0 < port < 65536 or time.monotonic() >= deadline:
        return None

    target_cascade_id = expected_cascade_id
    input_time: str | None = None
    cancel_sent = False
    marker_written = False
    stop_time = _parse_activity_timestamp(interrupted_at)
    if stop_time is None:
        return None
    try:
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                body = get_all_cascade_trajectories(port, timeout_s=remaining)
            except (httpx.HTTPError, ValueError):
                time.sleep(min(_STOP_POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))
                continue
            if time.monotonic() >= deadline:
                return None
            summaries = body.get("trajectorySummaries") if isinstance(body, dict) else None
            if not isinstance(summaries, dict):
                time.sleep(min(_STOP_POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))
                continue
            if target_cascade_id is None:
                target_cascade_id = _running_root_cascade_id(summaries)
            elif wait_for_running and not cancel_sent:
                target_cascade_id = _running_root_cascade_id(summaries) or target_cascade_id
            if (
                idle_stop_confirmed
                and not cancel_sent
                and _running_root_cascade_id(summaries) is None
            ):
                if not _cascade_is_idle(summaries, conversation_id):
                    # No running root is not evidence of idle: an empty or partial
                    # response, or a malformed entry, may hide this session's turn.
                    time.sleep(min(_STOP_POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))
                    continue
                # An input that registered during the RPC may still run, so idle is not a stop.
                if should_cancel is not None and not should_cancel():
                    return None
                # An empty result distinguishes already idle from a cancelled cascade.
                return ""
            summary = summaries.get(target_cascade_id) if target_cascade_id is not None else None
            status = summary.get("status") if isinstance(summary, dict) else None
            if (
                status == _CASCADE_RUN_STATUS_IDLE
                and isinstance(summary, dict)
                and not cancel_sent
                and not wait_for_running
                and expected_cascade_id is not None
                and expected_input_at is not None
            ):
                observed_input = _parse_activity_timestamp(summary.get("lastUserInputTime"))
                current = read_bridge_state(bridge_dir)
                if (
                    observed_input == expected_input_at
                    and observed_input is not None
                    and observed_input < stop_time
                    and (not_before is None or expected_input_at >= not_before)
                    and _typed_root_cascade(summaries) == expected_cascade_id
                    and _running_root_cascade_id(summaries) is None
                    and time.monotonic() < deadline
                    and current is not None
                    and current.session_id == session_id
                    and current.conversation_id == conversation_id
                    and (should_cancel is None or should_cancel())
                ):
                    return ""
                return None
            if status == _CASCADE_RUN_STATUS_IDLE and cancel_sent:
                observed_input = (
                    summary.get("lastUserInputTime") if isinstance(summary, dict) else None
                )
                if observed_input != input_time or target_cascade_id is None or input_time is None:
                    return None
                current = read_bridge_state(bridge_dir)
                if (
                    time.monotonic() >= deadline
                    or current is None
                    or current.session_id != session_id
                    or current.conversation_id != conversation_id
                    or (should_cancel is not None and not should_cancel())
                ):
                    return None
                if not record_confirmed_agy_interrupt(
                    bridge_dir,
                    cascade_id=target_cascade_id,
                    last_user_input_time=input_time,
                    interrupted_at=interrupted_at,
                ):
                    return None
                return target_cascade_id
            if status == _CASCADE_RUN_STATUS_RUNNING and not cancel_sent:
                observed_input = (
                    summary.get("lastUserInputTime") if isinstance(summary, dict) else None
                )
                if not isinstance(observed_input, str) or not observed_input:
                    return None
                parsed_input = _parse_activity_timestamp(observed_input)
                if not_before is not None and (parsed_input is None or parsed_input < not_before):
                    if not wait_for_running:
                        return None
                    time.sleep(min(_STOP_POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))
                    continue
                if (
                    parsed_input is None
                    or parsed_input >= stop_time
                    or (expected_input_at is not None and parsed_input < expected_input_at)
                    or (
                        expected_cascade_id is not None
                        and not wait_for_running
                        and _running_root_cascade_id(summaries) != expected_cascade_id
                    )
                ):
                    return None
                input_time = observed_input
                remaining = deadline - time.monotonic()
                if remaining <= 0 or target_cascade_id is None:
                    return None
                expires_at = (datetime.now(UTC) + timedelta(seconds=remaining)).isoformat()
                marker_written = record_pending_agy_interrupt(
                    bridge_dir,
                    cascade_id=target_cascade_id,
                    last_user_input_time=input_time,
                    interrupted_at=interrupted_at,
                    expires_at=expires_at,
                )
                if not marker_written:
                    return None

                def still_owned() -> bool:
                    current = read_bridge_state(bridge_dir)
                    return bool(
                        current is not None
                        and current.session_id == session_id
                        and current.conversation_id == conversation_id
                        and (should_cancel is None or should_cancel())
                    )

                if not still_owned():
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not cancel_cascade_invocation(
                    port,
                    target_cascade_id,
                    timeout_s=remaining,
                    deadline=deadline,
                    should_send=still_owned,
                ):
                    return None
                cancel_sent = True
            elif not wait_for_running and not cancel_sent:
                return None
            time.sleep(min(_STOP_POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))
        return None
    finally:
        if marker_written:
            clear_pending_agy_interrupt(bridge_dir)
