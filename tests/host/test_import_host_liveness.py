"""The host's side of a local import's gated load: progress frames, the server's stop
and cancel frames, and the skip list a re-run sends.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from unittest import mock

import pytest

from omnigent.host import connect as connect_module
from omnigent.host.connect import HostProcess
from omnigent.host.frames import (
    MAX_IMPORT_SKIP_IDS,
    HostImportedLocalSession,
    HostImportLocalByIdFrame,
    HostImportLocalCancelFrame,
    HostImportLocalDoneFrame,
    HostImportLocalFrame,
    HostImportLocalProgressFrame,
    HostImportLocalProgressStopFrame,
    HostImportLocalSessionChunkFrame,
    HostImportLocalSessionFrame,
    ImportLocalSessionChunkAssembler,
    decode_host_frame,
    decode_imported_local_session_json,
    encode_host_frame,
)
from omnigent.host.identity import HostIdentity
from tests._helpers.import_host_harness import (
    HOST_ID,
    RecordingWs,
    local_session,
    patch_local_sessions,
)
from tests._helpers.polling import poll_until_async


def _host() -> HostProcess:
    return HostProcess(
        identity=HostIdentity(host_id=HOST_ID, name="laptop"),
        server_url="http://localhost:8000",
    )


def _sent(ws: RecordingWs, kind: type) -> list[Any]:
    return [
        frame for frame in (decode_host_frame(text) for text in ws.sent) if isinstance(frame, kind)
    ]


async def _wait_for_frame(ws: RecordingWs, kind: type) -> None:
    await poll_until_async(lambda: _sent(ws, kind), timeout_s=10)


def _three_sessions() -> Any:
    return patch_local_sessions(
        {f"s{i}": local_session(f"s{i}") for i in range(3)}, load_delay_s=0.15
    )


def _quick_heartbeats() -> Any:
    return mock.patch.object(connect_module, "_IMPORT_PROGRESS_INTERVAL_S", 0.02)


# ── progress frames ──────────────────────────────────────────────────────────────


def test_progress_frames_go_only_to_a_request_that_asks_for_them() -> None:
    async def run(progress: bool) -> RecordingWs:
        ws = RecordingWs()
        frame = HostImportLocalFrame(
            request_id="r1", source="claude", limit=5, allow_session_chunks=True, progress=progress
        )
        with _three_sessions(), _quick_heartbeats():
            await _host()._handle_import_local(ws.as_ws(), frame)
        return ws

    off = asyncio.run(run(progress=False))
    assert _sent(off, HostImportLocalProgressFrame) == []
    assert len(_sent(off, HostImportLocalDoneFrame)) == 1

    on = asyncio.run(run(progress=True))
    progress = _sent(on, HostImportLocalProgressFrame)
    # The first frame is the start, before anything is read; each later one reports the
    # host's count, which only grows.
    assert progress and progress[0].done == 0 and progress[0].total is None
    counts = [frame.done for frame in progress]
    assert counts == sorted(counts) and max(counts) <= 3
    assert all(frame.total in (None, 3) and frame.skipped == 0 for frame in progress)
    (done,) = _sent(on, HostImportLocalDoneFrame)
    assert done.skipped == 0 and done.failed == 0


def test_progress_stop_frame_ends_the_heartbeats_and_the_import_keeps_reading() -> None:
    async def scenario() -> RecordingWs:
        host = _host()
        ws = RecordingWs()
        frame = HostImportLocalFrame(
            request_id="r1", source="claude", limit=5, allow_session_chunks=True, progress=True
        )
        with _three_sessions(), _quick_heartbeats():
            task = asyncio.create_task(host._handle_import_local(ws.as_ws(), frame))
            await _wait_for_frame(ws, HostImportLocalProgressFrame)
            await host._dispatch_host_frame(ws.as_ws(), HostImportLocalProgressStopFrame("r1"))
            stopped_at = len(_sent(ws, HostImportLocalProgressFrame))
            await task
        assert len(_sent(ws, HostImportLocalProgressFrame)) == stopped_at
        assert host._import_heartbeats == {}
        return ws

    ws = asyncio.run(scenario())
    # Every session was still read and sent after the stop.
    assert len(_sent(ws, HostImportLocalSessionFrame)) == 3
    assert len(_sent(ws, HostImportLocalDoneFrame)) == 1


# ── the skip list ────────────────────────────────────────────────────────────────


def test_a_skipped_session_is_not_read_and_is_counted_on_the_done_frame() -> None:
    async def scenario() -> RecordingWs:
        ws = RecordingWs()
        frame = HostImportLocalFrame(
            request_id="r1",
            source="claude",
            limit=5,
            allow_session_chunks=True,
            skip_external_session_ids=["s0"],
        )
        with _three_sessions():
            await _host()._handle_import_local(ws.as_ws(), frame)
        return ws

    ws = asyncio.run(scenario())
    sent_ids = [
        frame.session.external_session_id for frame in _sent(ws, HostImportLocalSessionFrame)
    ]
    # The host reads oldest first, so the skipped newest-first entry is s0 and the rest follow.
    assert sent_ids == ["s2", "s1"]
    (done,) = _sent(ws, HostImportLocalDoneFrame)
    assert done.skipped == 1 and done.failed == 0


# ── cancel ───────────────────────────────────────────────────────────────────────


def test_cancel_frame_stops_the_read_without_a_done_frame(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> RecordingWs:
        host = _host()
        ws = RecordingWs()
        frame = HostImportLocalFrame(
            request_id="r1", source="claude", limit=5, allow_session_chunks=True
        )
        with _three_sessions():
            task = asyncio.create_task(host._handle_import_local(ws.as_ws(), frame))
            await _wait_for_frame(ws, HostImportLocalSessionFrame)
            await host._dispatch_host_frame(ws.as_ws(), HostImportLocalCancelFrame("r1"))
            with pytest.raises(asyncio.CancelledError):
                await task
        assert host._import_tasks == {}
        return ws

    with caplog.at_level(logging.INFO, logger=connect_module.__name__):
        ws = asyncio.run(scenario())
    assert _sent(ws, HostImportLocalDoneFrame) == []
    assert len(_sent(ws, HostImportLocalSessionFrame)) < 3
    finished = [r for r in caplog.records if r.getMessage() == "import_local finished (cancelled)"]
    assert len(finished) == 1
    assert finished[0].attributes["status"] == "cancelled"


def test_a_completed_import_reports_ok_and_leaves_no_task_behind(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        host = _host()
        ws = RecordingWs()
        frame = HostImportLocalFrame(
            request_id="r1", source="claude", limit=5, allow_session_chunks=True
        )
        with patch_local_sessions({"s0": local_session("s0")}):
            await host._handle_import_local(ws.as_ws(), frame)
        assert host._import_tasks == {} and host._import_heartbeats == {}

    with caplog.at_level(logging.INFO, logger=connect_module.__name__):
        asyncio.run(scenario())
    assert [r.getMessage() for r in caplog.records].count("import_local finished (ok)") == 1


# ── wire shapes ──────────────────────────────────────────────────────────────────


def test_a_default_request_keeps_the_legacy_wire_shape() -> None:
    text = encode_host_frame(HostImportLocalFrame(request_id="r", source="all", limit=3))
    message = json.loads(text)
    assert "progress" not in message and "skip_external_session_ids" not in message
    done = json.loads(
        encode_host_frame(HostImportLocalDoneFrame(request_id="r", status="ok", failed=1))
    )
    assert "skipped" not in done


def test_gated_request_fields_round_trip_and_the_skip_list_is_capped() -> None:
    ids = [f"s{i}" for i in range(MAX_IMPORT_SKIP_IDS + 5)]
    frame = HostImportLocalFrame(
        request_id="r", source="all", limit=3, progress=True, skip_external_session_ids=ids
    )
    decoded = decode_host_frame(encode_host_frame(frame))
    assert isinstance(decoded, HostImportLocalFrame)
    assert decoded.progress is True
    assert decoded.skip_external_session_ids == ids[:MAX_IMPORT_SKIP_IDS]

    by_id = decode_host_frame(
        encode_host_frame(
            HostImportLocalByIdFrame(
                request_id="r", source="claude", session_id="s", progress=True
            )
        )
    )
    assert isinstance(by_id, HostImportLocalByIdFrame) and by_id.progress is True


def test_progress_stop_cancel_and_done_skipped_frames_round_trip() -> None:
    progress = decode_host_frame(
        encode_host_frame(HostImportLocalProgressFrame(request_id="r", done=2, total=5, skipped=1))
    )
    assert progress == HostImportLocalProgressFrame("r", 2, 5, 1)
    unknown_total = decode_host_frame(
        '{"kind": "host.import_local_progress", "request_id": "r", "done": 1, "total": -3}'
    )
    assert isinstance(unknown_total, HostImportLocalProgressFrame) and unknown_total.total is None
    assert decode_host_frame(encode_host_frame(HostImportLocalCancelFrame("r"))) == (
        HostImportLocalCancelFrame("r")
    )
    assert decode_host_frame(encode_host_frame(HostImportLocalProgressStopFrame("r"))) == (
        HostImportLocalProgressStopFrame("r")
    )
    done = decode_host_frame(
        encode_host_frame(HostImportLocalDoneFrame(request_id="r", status="ok", skipped=4))
    )
    assert isinstance(done, HostImportLocalDoneFrame) and done.skipped == 4


# ── chunk reassembly ─────────────────────────────────────────────────────────────

_SESSION_JSON = json.dumps(
    {
        "external_session_id": "s0",
        "workspace": None,
        "items": [],
        "title": None,
        "source": "claude",
        "archived": False,
    }
)


def test_add_text_returns_the_session_json_for_the_caller_to_decode() -> None:
    frame = HostImportLocalSessionChunkFrame(
        request_id="r", total=1, seq=0, last=True, data=_SESSION_JSON
    )
    text = ImportLocalSessionChunkAssembler().add_text(frame)
    assert text == _SESSION_JSON
    session = decode_imported_local_session_json(text)
    assert isinstance(session, HostImportedLocalSession)
    assert session.external_session_id == "s0"


def test_add_still_decodes_the_reassembled_session() -> None:
    frame = HostImportLocalSessionChunkFrame(
        request_id="r", total=1, seq=0, last=True, data=_SESSION_JSON
    )
    session = ImportLocalSessionChunkAssembler().add(frame)
    assert session is not None and session.external_session_id == "s0"


def test_an_undecodable_reassembled_session_fails_only_when_decoded() -> None:
    frame = HostImportLocalSessionChunkFrame(
        request_id="r", total=1, seq=0, last=True, data="{not json"
    )
    text = ImportLocalSessionChunkAssembler().add_text(frame)
    assert text == "{not json"
    with pytest.raises(ValueError, match="not valid JSON"):
        decode_imported_local_session_json(text)
