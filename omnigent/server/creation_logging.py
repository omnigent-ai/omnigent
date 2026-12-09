"""Debug-log contract for server-received session creation requests."""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Iterator
from typing import Literal

from omnigent.debug_logging import (
    add_audit_attrs,
    current_request_audit_attrs,
    debug_event,
    set_current_runner_id,
    set_current_session_id,
)
from omnigent.runtime.telemetry import telemetry_guarded
from omnigent.server.session_metadata_logging import harness_attributes

_logger = logging.getLogger("omnigent.server.creation")

CreationStageAttribute = Literal[
    "create_persistence_ms",
    "create_identity_ms",
    "create_acl_ms",
    "create_host_launch_ms",
]

RunnerConnectWaitOutcome = Literal["connected", "not_connected", "cancelled", "error"]


@telemetry_guarded
def record_runner_connect_wait(duration_s: float, outcome: RunnerConnectWaitOutcome) -> None:
    """Record one tunnel wait, including recovery waits and already-connected runners.

    This is time spent waiting at the caller, not time since launch. Multiple
    callers may wait for the same runner; refusals before a wait are excluded.
    """
    from opentelemetry import metrics

    metrics.get_meter("omnigent.server").create_histogram(
        "omnigent.server.runner.connect_wait.duration",
        unit="s",
        description="Time spent waiting for a runner tunnel, by wait outcome.",
    ).record(duration_s, {"outcome": outcome})


@contextlib.contextmanager
def creation_stage(attribute: CreationStageAttribute) -> Iterator[None]:
    """Accumulate one create-stage duration on the request audit row.

    A stage may occur more than once in one request (for example, the
    conversation insert and a post-initial-items refresh are both persistence
    work), so repeated measurements add to the existing value.

    :param attribute: Bounded audit attribute that receives elapsed
        milliseconds.
    """
    started_at = time.perf_counter()
    try:
        yield
    finally:
        elapsed_ms = (time.perf_counter() - started_at) * 1000
        existing = current_request_audit_attrs().get(attribute)
        total_ms = elapsed_ms + (float(existing) if existing is not None else 0.0)
        add_audit_attrs(**{attribute: total_ms})


def creation_metadata(
    *,
    parent_session_id: str | None,
    host_type: str,
    created_by_session_id: str | None = None,
) -> None:
    """Classify validated creates before persistence or launch can fail."""
    add_audit_attrs(
        creation_kind="child" if parent_session_id else "top_level",
        host_type=host_type,
        created_by_session_id=created_by_session_id,
    )


def session_created(
    session_id: str,
    runner_id: str | None = None,
    parent_session_id: str | None = None,
    *,
    agent_id: str | None = None,
    harness: str | None = None,
    created_by_session_id: str | None = None,
) -> None:
    """Publish the request-to-session link immediately after persistence.

    ``parent_session_id`` is the spawning parent for a sub-agent child (``None``
    for a top-level session); logging it on the creation row is what lets a
    debug-log query join a child back to its parent session.
    ``created_by_session_id`` links an independent worker to its creator.
    """
    set_current_session_id(session_id)
    set_current_runner_id(runner_id)
    add_audit_attrs(session_id=session_id, runner_id=runner_id)
    _logger.info(
        "Session persisted",
        extra=debug_event(
            "session_created",
            session_id=session_id,
            runner_id=runner_id,
            agent_id=agent_id,
            session_kind="sub_agent" if parent_session_id else "default",
            parent_session_id=parent_session_id,
            created_by_session_id=created_by_session_id,
            creation_kind=current_request_audit_attrs().get("creation_kind", "unknown"),
            **harness_attributes(harness, source="create_selection"),
        ),
    )
