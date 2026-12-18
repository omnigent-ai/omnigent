"""CaptureWorkingCopy: ask for a working-copy capture and stream its state until it ends."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path

from google.protobuf.timestamp_pb2 import Timestamp

from omnigent.api.workspace.v1alpha1.workspace_pb2 import (
    CapturePhase,
    CaptureProblem,
    CaptureWorkingCopyResponse,
)
from omnigent.api.workspace.v1alpha1.workspace_pb2 import WorkingCopySnapshot as SnapshotMessage
from omnigent.host.workspace_git import snapshot_subscriptions as subscriptions
from omnigent.host.workspace_git import snapshots
from omnigent.host.workspace_git.runner import (
    CheckedRepository,
    Deadline,
    GitError,
    checked_or_discovered,
)
from omnigent.host.workspace_git.working_copy import LISTING_DEADLINE_S

_PHASES: dict[subscriptions.CapturePhase, CapturePhase] = {
    subscriptions.CapturePhase.QUEUED: CapturePhase.CAPTURE_PHASE_QUEUED,
    subscriptions.CapturePhase.READING_HEAD: CapturePhase.CAPTURE_PHASE_READING_HEAD,
    subscriptions.CapturePhase.SCANNING: CapturePhase.CAPTURE_PHASE_SCANNING,
    subscriptions.CapturePhase.RECORDING: CapturePhase.CAPTURE_PHASE_RECORDING,
    subscriptions.CapturePhase.PUBLISHING: CapturePhase.CAPTURE_PHASE_PUBLISHING,
    subscriptions.CapturePhase.DONE: CapturePhase.CAPTURE_PHASE_DONE,
    subscriptions.CapturePhase.FAILED: CapturePhase.CAPTURE_PHASE_FAILED,
}
_PROBLEMS: dict[subscriptions.CaptureProblem, CaptureProblem] = {
    subscriptions.CaptureProblem.UNAVAILABLE: CaptureProblem.CAPTURE_PROBLEM_UNAVAILABLE,
    subscriptions.CaptureProblem.TIMED_OUT: CaptureProblem.CAPTURE_PROBLEM_TIMED_OUT,
    subscriptions.CaptureProblem.GIT_FAILED: CaptureProblem.CAPTURE_PROBLEM_GIT_FAILED,
    subscriptions.CaptureProblem.BUSY: CaptureProblem.CAPTURE_PROBLEM_BUSY,
}


def failed(problem: CaptureProblem) -> CaptureWorkingCopyResponse:
    """The one message of a call answered FAILED at once."""
    return CaptureWorkingCopyResponse(phase=CapturePhase.CAPTURE_PHASE_FAILED, problem=problem)


async def capture_working_copy(
    root: Path, checked: CheckedRepository, workspace: Path
) -> AsyncGenerator[CaptureWorkingCopyResponse, None]:
    """Join or start a capture of the repository at ``root``, and stream it until it ends.

    :param checked: The repository a folder check already found at ``root``.
    :param workspace: The workspace the call reads, for the store's sandbox check.
    """
    manager = snapshots.working_copy_snapshots()
    if manager is None:
        yield failed(CaptureProblem.CAPTURE_PROBLEM_UNAVAILABLE)
        return
    try:
        repository = await checked_or_discovered(root, Deadline(LISTING_DEADLINE_S), checked)
    except GitError:
        yield failed(CaptureProblem.CAPTURE_PROBLEM_GIT_FAILED)
        return
    if repository is None:
        yield failed(CaptureProblem.CAPTURE_PROBLEM_NOT_A_REPOSITORY)
        return
    handle = await manager.request_capture(repository, workspace)
    try:
        async with aclosing(handle.updates()) as updates:
            async for update in updates:
                yield _message(update, repository.prefix)
    finally:
        handle.close()  # also when the call ends before its first message is read


def _message(update: subscriptions.CaptureUpdate, prefix: str) -> CaptureWorkingCopyResponse:
    """``update`` as the call's message, counting only files under the folder it named."""
    message = CaptureWorkingCopyResponse(
        capture_id=update.capture_id,
        phase=_PHASES[update.phase],
        joined=update.joined,
        reused=update.reused,
        still_running=update.still_running,
    )
    if update.started_at:
        message.started_at.CopyFrom(_timestamp(update.started_at))
    if update.retry_at is not None:
        message.retry_at.CopyFrom(_timestamp(update.retry_at))
    if update.problem is not None:
        message.problem = _PROBLEMS[update.problem]
    snapshot = update.snapshot
    if update.phase is subscriptions.CapturePhase.DONE and snapshot is not None:
        message.snapshot.CopyFrom(
            SnapshotMessage(
                commit=snapshot.commit or "",
                captured_at_unix=int(snapshot.captured_at),
                skipped_files=snapshot.skipped_under(prefix),
            )
        )
    return message


def _timestamp(unix: float) -> Timestamp:
    stamp = Timestamp()
    stamp.FromNanoseconds(int(unix * 1e9))
    return stamp
