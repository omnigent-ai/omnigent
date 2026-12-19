"""The launch reaper consults the server before failing an expired dispatch.

A lost start acknowledgment does not prove a child never started, so an expired
dispatch whose result the server still holds is handed to recovery rather than
reported to the parent as failed.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from omnigent.runner import subagent_work
from omnigent.runner.subagent_work import _ChildDispatchState

_PARENT = "conv_parent_reaper"
_CHILD = "conv_child_reaper"
# Well past any launch budget, so every entry under test has expired.
_LATER = 1e12


@pytest.fixture
def tracked_dispatch() -> Iterator[subagent_work._SubagentWorkEntry]:
    """One registered dispatch, with the module's global registries scrubbed."""
    subagent_work._subagent_work_by_child.clear()
    subagent_work._subagent_work_by_parent.clear()
    entry = subagent_work.register_subagent_work(
        parent_session_id=_PARENT,
        child_session_id=_CHILD,
        agent="worker",
        title="work",
    )
    try:
        yield entry
    finally:
        subagent_work._subagent_work_by_child.clear()
        subagent_work._subagent_work_by_parent.clear()


def _reap(
    state: _ChildDispatchState | None,
    *,
    delivered: list[tuple[str, str]],
) -> list[subagent_work._SubagentWorkEntry]:
    """Sweep once with the server reporting ``state`` for the tracked child."""
    return subagent_work.reap_stalled_subagent_launches(
        now=_LATER,
        timeout_s=180.0,
        mark_terminal=lambda child_id, *, status, output: delivered.append((child_id, status)),
        child_states={} if state is None else {_CHILD: state},
    )


def test_live_child_is_handed_to_recovery_instead_of_failed(tracked_dispatch) -> None:
    """The child is working; failing it would wake the parent with a false error."""
    # Given: the server still holds this dispatch's undrained result.
    delivered: list[tuple[str, str]] = []

    # When
    reaped = _reap(
        _ChildDispatchState(status="in_progress", dispatch_id=tracked_dispatch.work_id),
        delivered=delivered,
    )

    # Then
    assert reaped == []
    assert delivered == []
    assert tracked_dispatch.status == "waiting"
    assert tracked_dispatch.launch_timed_out is False
    assert tracked_dispatch.awaiting_child_start_since is None


def test_a_late_start_edge_still_promotes_a_handed_over_dispatch(tracked_dispatch) -> None:
    """Standing aside must not strand the dispatch outside the running lifecycle."""
    # Given
    _reap(
        _ChildDispatchState(status="in_progress", dispatch_id=tracked_dispatch.work_id),
        delivered=[],
    )

    # When: the acknowledgment arrives after the sweep.
    subagent_work.mark_subagent_work_started(_CHILD)

    # Then
    assert tracked_dispatch.status == "running"


def test_terminal_child_is_handed_to_recovery_for_its_real_result(tracked_dispatch) -> None:
    """A finished child's own outcome beats a synthesised launch timeout."""
    # Given
    delivered: list[tuple[str, str]] = []

    # When
    reaped = _reap(
        _ChildDispatchState(status="completed", dispatch_id=tracked_dispatch.work_id),
        delivered=delivered,
    )

    # Then
    assert reaped == []
    assert delivered == []
    assert tracked_dispatch.status == "waiting"


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(None, id="not-listed-or-unreadable"),
        pytest.param(
            _ChildDispatchState(status=None, dispatch_id="subagent_other"), id="no-server-status"
        ),
        pytest.param(
            _ChildDispatchState(status="in_progress", dispatch_id=None),
            id="result-already-drained",
        ),
        pytest.param(
            _ChildDispatchState(status="in_progress", dispatch_id="subagent_other"),
            id="receipt-names-another-dispatch",
        ),
    ],
)
def test_expired_dispatch_still_fails_when_the_server_adds_nothing(
    tracked_dispatch, state: _ChildDispatchState | None
) -> None:
    """Recovery only acts on an undrained result for this dispatch; otherwise the
    local timeout remains the best verdict."""
    # Given
    delivered: list[tuple[str, str]] = []

    # When
    reaped = _reap(state, delivered=delivered)

    # Then
    assert [entry.child_session_id for entry in reaped] == [_CHILD]
    assert delivered == [(_CHILD, "failed")]
    assert tracked_dispatch.launch_timed_out is True


def test_sweep_without_a_reader_keeps_judging_locally(tracked_dispatch) -> None:
    """Callers that pass no server view behave exactly as before."""
    # Given
    delivered: list[tuple[str, str]] = []

    # When
    reaped = subagent_work.reap_stalled_subagent_launches(
        now=_LATER,
        timeout_s=180.0,
        mark_terminal=lambda child_id, *, status, output: delivered.append((child_id, status)),
    )

    # Then
    assert [entry.child_session_id for entry in reaped] == [_CHILD]
    assert tracked_dispatch.launch_timed_out is True


def test_expired_launches_drive_which_parents_are_read(tracked_dispatch) -> None:
    """The reader runs per expired parent, so a quiet sweep costs no server call."""
    # Given
    reads: list[str] = []

    async def _reader(parent_id: str) -> dict[str, _ChildDispatchState]:
        reads.append(parent_id)
        return {}

    # When: nothing has expired yet.
    import asyncio

    assert subagent_work.expired_subagent_launches(now=tracked_dispatch.created_at + 1.0) == []
    asyncio.run(subagent_work._expired_child_states(_reader))
    quiet_reads = list(reads)

    # Then: only once the dispatch expires is its parent read.
    tracked_dispatch.created_at -= 100_000.0
    asyncio.run(subagent_work._expired_child_states(_reader))
    assert quiet_reads == []
    assert reads == [_PARENT]
