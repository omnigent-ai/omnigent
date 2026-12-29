"""CaptureWorkingCopy: asking a host for a working-copy capture and following it to its end."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import sys
from collections.abc import AsyncGenerator, AsyncIterator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from omnigent.api.workspace.v1alpha1.workspace_pb2 import (
    CapturePhase,
    CaptureProblem,
    CaptureWorkingCopyRequest,
    CaptureWorkingCopyResponse,
    GetCapabilitiesRequest,
)
from omnigent.host import workspace_service
from omnigent.host.frames import HostWorkspaceCallFrame, HostWorkspaceCancelFrame
from omnigent.host.workspace_git import (
    snapshot_capture,
    snapshot_subscriptions,
    snapshots,
    working_copy_capture,
)
from omnigent.host.workspace_service import (
    WorkspaceService,
    serve_tunnel_call,
    start_workspace_socket,
)
from omnigent.host.workspace_tokens import mint_token
from omnigent.server.workspace_api import HostTarget, HostWorkspaceService, PullRequestRoute
from omnigent.workspace_fs import WorkspaceReader
from tests._helpers.connect_stream import connect_frame
from tests._helpers.polling import poll_until_async
from tests.host.test_workspace_git_runner import _repository
from tests.host.test_workspace_snapshot_comparison import _changes, snapshots_on
from tests.host.test_workspace_stream_cancel import _Tunnel

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="stores use POSIX locks")

__all__ = ["snapshots_on"]  # the fixture, shared with the snapshot comparison tests

_FAILED = CapturePhase.CAPTURE_PHASE_FAILED


def _edited(tmp_path: Path) -> Path:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    return root


async def _over_tunnel(
    root: Path, method: str, request: Any, *, stamp: bool | None = None
) -> list[Any]:
    """The responses a tunnel call answers with, as the server decodes them."""
    frame = HostWorkspaceCallFrame(
        "req_1", str(root), method, request.SerializeToString(), working_copy_snapshot=stamp
    )
    replies = [
        reply async for reply in serve_tunnel_call(lambda ws: WorkspaceReader(Path(ws)), frame)
    ]
    assert replies[-1].done and replies[-1].error_code is None, replies[-1]
    response_type = workspace_service.WORKSPACE_METHODS[method].response_type
    return [response_type.FromString(reply.message) for reply in replies if reply.message]


def _hold_captures(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Holds every capture before it starts until the event is set."""
    release = asyncio.Event()
    real = snapshot_capture.capture

    async def held(*args: Any, **kwargs: Any) -> Any:
        await release.wait()
        return await real(*args, **kwargs)

    monkeypatch.setattr(snapshot_capture, "capture", held)
    return release


@pytest.mark.usefixtures("snapshots_on")
async def test_a_capture_streams_its_phases_and_ends_with_the_snapshot_listings_return(
    tmp_path: Path,
) -> None:
    root = _edited(tmp_path)

    responses = await _over_tunnel(root, "CaptureWorkingCopy", CaptureWorkingCopyRequest())

    assert [response.phase for response in responses] == [
        CapturePhase.CAPTURE_PHASE_QUEUED,
        CapturePhase.CAPTURE_PHASE_READING_HEAD,
        CapturePhase.CAPTURE_PHASE_SCANNING,
        CapturePhase.CAPTURE_PHASE_RECORDING,
        CapturePhase.CAPTURE_PHASE_PUBLISHING,
        CapturePhase.CAPTURE_PHASE_DONE,
    ]
    done = responses[-1]
    assert done.capture_id and not done.joined and done.started_at.seconds > 0
    listed = await _changes(root)
    assert done.snapshot.commit and done.snapshot.commit == listed.base.snapshot.commit
    assert done.snapshot.captured_at_unix == listed.base.snapshot.captured_at_unix


@pytest.mark.parametrize("flag", [False, True], ids=["flag off", "flag on"])
async def test_the_host_lists_capture_only_with_snapshots_on_and_answers_unavailable_without(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: bool
) -> None:
    root = _edited(tmp_path)
    monkeypatch.setattr(workspace_service.snapshots, "available", lambda: flag)
    monkeypatch.setattr(workspace_service.snapshots, "working_copy_snapshots", lambda: None)

    (listed,) = await _over_tunnel(root, "GetCapabilities", GetCapabilitiesRequest())
    responses = await _over_tunnel(root, "CaptureWorkingCopy", CaptureWorkingCopyRequest())

    assert ("CaptureWorkingCopy" in listed.capabilities) is flag
    assert [(each.phase, each.problem) for each in responses] == [
        (_FAILED, CaptureProblem.CAPTURE_PROBLEM_UNAVAILABLE)
    ]


@pytest.mark.parametrize(("stamp", "on"), [(True, True), (False, False), (None, False)])
async def test_the_servers_stamp_turns_snapshots_on_for_its_call_where_the_host_flag_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stamp: bool | None, on: bool
) -> None:
    root = _edited(tmp_path)
    monkeypatch.setattr(snapshots, "enabled", lambda: False)
    monkeypatch.setattr(snapshots, "_host", snapshots._Host())

    (listed,) = await _over_tunnel(root, "GetCapabilities", GetCapabilitiesRequest(), stamp=stamp)

    assert ("CaptureWorkingCopy" in listed.capabilities) is on
    # The stamp lasts only for its call.
    assert not snapshots.available()


@pytest.mark.usefixtures("snapshots_on")
async def test_a_workspace_outside_any_repository_is_told_so(tmp_path: Path) -> None:
    folder = tmp_path / "plain"
    folder.mkdir()

    responses = await _over_tunnel(folder, "CaptureWorkingCopy", CaptureWorkingCopyRequest())

    assert [(each.phase, each.problem) for each in responses] == [
        (_FAILED, CaptureProblem.CAPTURE_PROBLEM_NOT_A_REPOSITORY)
    ]


async def _first(stream: AsyncGenerator[CaptureWorkingCopyResponse, None]) -> Any:
    return await asyncio.wait_for(anext(stream), 15)


@pytest.mark.usefixtures("snapshots_on")
async def test_one_session_holds_at_most_four_capture_streams_on_the_direct_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _edited(tmp_path)
    release = _hold_captures(monkeypatch)

    def opened(session: str) -> AsyncGenerator[CaptureWorkingCopyResponse, None]:
        service = WorkspaceService(
            lambda _ctx: WorkspaceReader(root), session_for=lambda _ctx: session
        )
        return cast(
            "AsyncGenerator[CaptureWorkingCopyResponse, None]",
            service.capture_working_copy(CaptureWorkingCopyRequest(), None),
        )

    held = [opened("s1") for _ in range(4)]
    over, elsewhere, later = opened("s1"), opened("s2"), opened("s1")
    try:
        firsts = [await _first(stream) for stream in held]
        refused = await _first(over)
        other = await _first(elsewhere)
        await held[0].aclose()
        again = await _first(later)

        assert {each.phase for each in firsts} == {CapturePhase.CAPTURE_PHASE_QUEUED}
        assert (refused.phase, refused.problem) == (_FAILED, CaptureProblem.CAPTURE_PROBLEM_BUSY)
        assert other.joined and again.joined
    finally:
        # Closed here, so the next test starts with no stream counted for either session.
        release.set()
        for stream in [*held, over, elsewhere, later]:
            await stream.aclose()


def _route(session: str) -> PullRequestRoute:
    async def no_vouch(_pr_url: str) -> None:
        return None

    async def as_reported(payload: dict[str, Any], _sent_at: float) -> dict[str, Any]:
        return payload

    return PullRequestRoute(session, vouch=no_vouch, overview=as_reported)


async def test_the_server_forwards_at_most_four_capture_streams_per_session(
    tmp_path: Path,
) -> None:
    tunnel = _Tunnel(tmp_path)

    def opened(session: str) -> AsyncGenerator[CaptureWorkingCopyResponse, None]:
        service = HostWorkspaceService(
            HostTarget(tunnel.registry, tunnel.conn, str(tmp_path)),
            content_search=True,
            pull_requests=_route(session),
        )
        return cast(
            "AsyncGenerator[CaptureWorkingCopyResponse, None]",
            service.capture_working_copy(CaptureWorkingCopyRequest(), None),  # type: ignore[arg-type]
        )

    held = [opened("s1") for _ in range(4)]
    waiting = [asyncio.ensure_future(anext(stream)) for stream in held]
    await poll_until_async(lambda: len(tunnel.conn.pending_workspace_calls) == 4, timeout_s=5)
    refused = await _first(opened("s1"))
    other = asyncio.ensure_future(anext(opened("s2")))
    await poll_until_async(lambda: len(tunnel.conn.pending_workspace_calls) == 5, timeout_s=5)

    assert (refused.phase, refused.problem) == (_FAILED, CaptureProblem.CAPTURE_PROBLEM_BUSY)
    calls = [frame for frame in tunnel.sent if isinstance(frame, HostWorkspaceCallFrame)]
    assert len(calls) == 5  # the refused one never reached the host
    for pending in [*waiting, other]:
        pending.cancel()
    await asyncio.gather(*waiting, other, return_exceptions=True)
    for stream in held:
        await stream.aclose()


async def test_a_capture_stream_whose_caller_leaves_is_cancelled_on_the_host(
    tmp_path: Path,
) -> None:
    tunnel = _Tunnel(tmp_path)
    stream = cast(
        "AsyncGenerator[object, None]",
        tunnel.service.capture_working_copy(CaptureWorkingCopyRequest(), None),  # type: ignore[arg-type]
    )
    first = asyncio.ensure_future(anext(stream))
    await poll_until_async(lambda: tunnel.conn.pending_workspace_calls, timeout_s=5)
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)

    await stream.aclose()

    assert tunnel.cancels() == [HostWorkspaceCancelFrame(tunnel.call().request_id)]


@pytest.mark.usefixtures("snapshots_on")
@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="needs Unix sockets")
async def test_the_direct_socket_counts_capture_streams_by_the_session_its_token_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _edited(tmp_path)
    release = _hold_captures(monkeypatch)
    listener = await start_workspace_socket(lambda ws: WorkspaceReader(Path(ws)), host_id="h")
    assert listener is not None

    def bearer(session: str) -> dict[str, str]:
        token, _ = mint_token(
            listener.token_key, host_id="h", session_id=session, workspace=str(root)
        )
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/connect+json",
        }

    transport = httpx.AsyncHTTPTransport(uds=str(listener.path))
    path = "/omnigent.api.workspace.v1alpha1.WorkspaceService/CaptureWorkingCopy"
    try:
        held, refused, other = await _first_messages(transport, path, bearer)
    finally:
        release.set()
        await listener.stop()

    assert all(b"CAPTURE_PHASE_QUEUED" in each for each in held)
    assert b"CAPTURE_PROBLEM_BUSY" in refused
    assert b"CAPTURE_PHASE_QUEUED" in other


async def _first_messages(
    transport: httpx.AsyncHTTPTransport, path: str, bearer: Any
) -> tuple[list[bytes], bytes, bytes]:
    """Four streams for s1, a fifth for s1 and one for s2, each to its first message."""
    async with contextlib.AsyncExitStack() as stack:
        http = await stack.enter_async_context(
            httpx.AsyncClient(transport=transport, base_url="http://workspace")
        )

        reading: list[AsyncIterator[bytes]] = []  # each kept, so its stream stays open

        async def first_message(session: str) -> bytes:
            response = await stack.enter_async_context(
                http.stream("POST", path, content=connect_frame(b"{}"), headers=bearer(session))
            )
            assert response.status_code == 200
            reading.append(response.aiter_bytes())
            return await anext(reading[-1])

        held = [await first_message("s1") for _ in range(4)]
        refused = await first_message("s1")
        other = await first_message("s2")
        return held, refused, other


@pytest.mark.usefixtures("snapshots_on")
async def test_done_counts_only_the_files_left_out_under_the_folder_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _edited(tmp_path)
    (root / "sub").mkdir()
    (root / "sub" / "kept.txt").write_text("kept\n")
    for big in (root / "sub" / "big.bin", root / "elsewhere.bin"):
        big.write_bytes(b"x" * 64)
    monkeypatch.setattr(snapshot_capture, "MAX_FILE_BYTES", 32)

    responses = await _over_tunnel(root / "sub", "CaptureWorkingCopy", CaptureWorkingCopyRequest())
    whole = await _over_tunnel(root, "CaptureWorkingCopy", CaptureWorkingCopyRequest())
    listed = await _changes(root / "sub")

    assert responses[-1].phase == CapturePhase.CAPTURE_PHASE_DONE
    assert responses[-1].snapshot.skipped_files == 1 == listed.base.snapshot.skipped_files
    assert whole[-1].snapshot.skipped_files == 2  # answered from the same capture
    assert whole[-1].reused


def test_files_left_out_whose_paths_werent_kept_count_for_every_folder() -> None:
    snapshot = snapshot_capture.WorkingCopySnapshot(
        head="h",
        commit=None,
        captured_at=0.0,
        skipped_files=4,
        index_state=None,
        skipped_paths=("a/one.bin", "a/b/two.bin", "ab/three.bin"),
    )

    assert [snapshot.skipped_under(prefix) for prefix in ("", "a/", "a/b/", "c/")] == [4, 3, 2, 1]


@pytest.mark.usefixtures("snapshots_on")
async def test_a_call_that_ends_before_following_its_capture_leaves_no_subscription(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _edited(tmp_path)
    release = _hold_captures(monkeypatch)

    async def gone_at_once(_self: object) -> AsyncGenerator[object, None]:
        raise asyncio.CancelledError  # e.g. the caller left before the first message
        yield  # pragma: no cover

    monkeypatch.setattr(snapshot_subscriptions.CaptureHandle, "updates", gone_at_once)
    with pytest.raises(asyncio.CancelledError):
        await _over_tunnel(root, "CaptureWorkingCopy", CaptureWorkingCopyRequest())

    manager = workspace_service.snapshots.working_copy_snapshots()
    assert manager is not None
    assert [len(state.subscriptions) for state in manager._checkouts.values()] == [0]
    release.set()


@pytest.mark.parametrize("phase", list(snapshot_subscriptions.CapturePhase))
def test_every_capture_phase_has_its_wire_value(
    phase: snapshot_subscriptions.CapturePhase,
) -> None:
    message = working_copy_capture._message(
        snapshot_subscriptions.CaptureUpdate("7", phase), prefix=""
    )

    assert CapturePhase.Name(message.phase) == f"CAPTURE_PHASE_{phase.name}"


@pytest.mark.parametrize("problem", list(snapshot_subscriptions.CaptureProblem))
def test_every_capture_problem_has_its_wire_value(
    problem: snapshot_subscriptions.CaptureProblem,
) -> None:
    update = snapshot_subscriptions.CaptureUpdate(
        "7", snapshot_subscriptions.CapturePhase.FAILED, problem=problem
    )

    message = working_copy_capture._message(update, prefix="")

    assert CaptureProblem.Name(message.problem) == f"CAPTURE_PROBLEM_{problem.name}"


@pytest.mark.parametrize(
    ("update", "expected"),
    [
        (
            snapshot_subscriptions.CaptureUpdate(
                "7",
                snapshot_subscriptions.CapturePhase.FAILED,
                problem=snapshot_subscriptions.CaptureProblem.TIMED_OUT,
                retry_at=1_700_000_030.5,
            ),
            {"retry_at_ns": 1_700_000_030_500_000_000, "started": False, "snapshot": False},
        ),
        (
            snapshot_subscriptions.CaptureUpdate(
                "7",
                snapshot_subscriptions.CapturePhase.SCANNING,
                joined=True,
                started_at=1_700_000_000.25,
                still_running=True,
            ),
            {"joined": True, "still_running": True, "started": True, "snapshot": False},
        ),
        (
            snapshot_subscriptions.CaptureUpdate(
                "7",
                snapshot_subscriptions.CapturePhase.DONE,
                reused=True,
                snapshot=snapshot_capture.WorkingCopySnapshot(
                    head="h",
                    commit="c",
                    captured_at=1_700_000_010.9,
                    skipped_files=3,
                    index_state=None,
                    skipped_paths=("sub/a.bin", "b.bin"),
                ),
            ),
            {
                "reused": True,
                "started": False,
                "snapshot": True,
                "skipped": 2,
                "captured_at": 1_700_000_010,
            },
        ),
    ],
    ids=["timed-out", "joined-and-running", "reused-done"],
)
def test_a_capture_update_keeps_its_details_on_the_wire(
    update: snapshot_subscriptions.CaptureUpdate, expected: dict[str, Any]
) -> None:
    """The folder asked for is ``sub``: a file left out elsewhere doesn't count."""
    message = working_copy_capture._message(update, prefix="sub/")

    assert message.capture_id == "7"
    assert message.joined is expected.get("joined", False)
    assert message.reused is expected.get("reused", False)
    assert message.still_running is expected.get("still_running", False)
    assert message.HasField("started_at") is expected["started"]
    assert message.HasField("snapshot") is expected["snapshot"]
    if "retry_at_ns" in expected:
        assert message.retry_at.ToNanoseconds() == expected["retry_at_ns"]
    else:
        assert not message.HasField("retry_at")
    if expected["snapshot"]:
        assert message.snapshot.commit == "c"
        assert message.snapshot.captured_at_unix == expected["captured_at"]
        # One named under sub/, and one whose path wasn't kept, which could be anywhere.
        assert message.snapshot.skipped_files == expected["skipped"]
