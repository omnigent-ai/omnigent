"""The host logs each local import batch's start and finish, with its counts.
Counts cover whole and chunked sessions, unreadable ones, and a cancelled batch.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import unittest
from typing import Any

from omnigent.host import connect as host_connect
from omnigent.host import frames as host_frames
from omnigent.host.frames import HostImportLocalFrame
from tests._helpers.import_host_harness import (
    ImportPatchTestCase,
    RecordingWs,
    TunnelPair,
    local_session,
    patch_local_sessions,
)


def _events(records: list[logging.LogRecord], name: str) -> list[dict[str, Any]]:
    return [
        dict(getattr(record, "attributes", {}))
        for record in records
        if getattr(record, "event_name", None) == name
    ]


class HostImportEventsTest(ImportPatchTestCase):
    def test_host_logs_start_and_finish_with_counts(self) -> None:
        # A server without chunk support: the oversized session fails on the host.
        self.setattr(host_frames, "RUNNER_TUNNEL_MAX_MESSAGE_BYTES", 4096)
        sessions: dict[str, Any] = {
            "ok": local_session("ok"),
            "unreadable": OSError("disk"),
            "huge": local_session("huge", items=40, text="z" * 200),
        }
        recorder = RecordingWs()
        with patch_local_sessions(sessions):
            with self.assertLogs(host_connect.__name__, level=logging.INFO) as logs:
                asyncio.run(
                    TunnelPair().host._handle_import_local(
                        recorder.as_ws(),
                        HostImportLocalFrame(
                            request_id="req-1", source="all", limit=5, progress=True
                        ),
                    )
                )
        (started,) = _events(logs.records, "import_local_started")
        assert (started["request_id"], started["source"], started["progress"]) == (
            "req-1",
            "all",
            True,
        )
        assert started["allow_session_chunks"] is False
        (finished,) = _events(logs.records, "import_local_finished")
        assert finished["status"] == "ok"
        assert (finished["total"], finished["sent"], finished["chunked"], finished["failed"]) == (
            3,
            1,
            0,
            2,
        )
        assert isinstance(finished["duration_ms"], int)

    def test_host_counts_chunked_sessions(self) -> None:
        self.setattr(host_frames, "IMPORT_SESSION_CHUNK_CHARS", 256)
        sessions: dict[str, Any] = {
            "ok": local_session("ok"),
            "unreadable": OSError("disk"),
            "huge": local_session("huge", items=20, text="z" * 50),
        }
        recorder = RecordingWs()
        request = HostImportLocalFrame(
            request_id="req-1", source="all", limit=5, progress=True, allow_session_chunks=True
        )
        with patch_local_sessions(sessions):
            with self.assertLogs(host_connect.__name__, level=logging.INFO) as logs:
                asyncio.run(TunnelPair().host._handle_import_local(recorder.as_ws(), request))
        (started,) = _events(logs.records, "import_local_started")
        assert started["allow_session_chunks"] is True
        (finished,) = _events(logs.records, "import_local_finished")
        assert (finished["total"], finished["sent"], finished["chunked"], finished["failed"]) == (
            3,
            2,
            1,
            1,
        )
        kinds = [json.loads(text)["kind"] for text in recorder.sent]
        assert "host.import_local_session_chunk" in kinds and "host.import_local_session" in kinds

    def test_cancelled_host_import_is_recorded_as_cancelled(self) -> None:
        recorder = RecordingWs()

        async def scenario() -> None:
            host = TunnelPair().host
            with patch_local_sessions({"s0": local_session("s0")}, load_delay_s=1.0):
                task = asyncio.create_task(
                    host._handle_import_local(
                        recorder.as_ws(),
                        HostImportLocalFrame(request_id="req-2", source="all", limit=5),
                    )
                )
                await asyncio.sleep(0.2)
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        with self.assertLogs(host_connect.__name__, level=logging.INFO) as logs:
            asyncio.run(scenario())
        (finished,) = _events(logs.records, "import_local_finished")
        assert finished["status"] == "cancelled"


if __name__ == "__main__":
    unittest.main()
