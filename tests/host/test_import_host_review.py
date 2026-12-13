"""Host-side import fixes: the heartbeat stops with its tunnel, a listing failure
reports a generic reason, and a progress frame decodes an unknown total.
"""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest import mock

from websockets.exceptions import ConnectionClosed

from omnigent.host import connect as host_connect
from omnigent.host.frames import (
    HostImportLocalDoneFrame,
    HostImportLocalFrame,
    HostImportLocalProgressFrame,
    decode_host_frame,
)
from tests._helpers.import_host_harness import (
    ImportPatchTestCase,
    RecordingWs,
    TunnelPair,
    local_session,
    patch_local_sessions,
)


class _ClosedForHeartbeatWs(RecordingWs):
    """Records frames; a send from the heartbeat task finds the tunnel closed."""

    def __init__(self) -> None:
        super().__init__()
        self.heartbeat_attempts = 0

    async def send(self, text: str) -> None:
        task = asyncio.current_task()
        if task is not None and task.get_coro().__name__ == "_heartbeat":  # type: ignore[union-attr]
            self.heartbeat_attempts += 1
            raise ConnectionClosed(None, None)
        await super().send(text)


class HostHandlerTest(ImportPatchTestCase):
    def test_heartbeat_stops_once_the_tunnel_is_closed(self) -> None:
        self.setattr(host_connect, "_IMPORT_PROGRESS_INTERVAL_S", 0.03)

        async def scenario() -> None:
            host = TunnelPair().host
            ws = _ClosedForHeartbeatWs()
            with patch_local_sessions({"s0": local_session("s0")}, load_delay_s=0.4):
                await host._handle_import_local(
                    ws.as_ws(),
                    HostImportLocalFrame(request_id="r", source="all", limit=5, progress=True),
                )
            # Without the stop it retries every 30 ms through the 0.4 s read.
            assert ws.heartbeat_attempts == 1

        asyncio.run(scenario())

    def _done_after_listing_raises(self, exc: Exception) -> HostImportLocalDoneFrame:
        def _recent(_source: str, *, limit: int) -> tuple[str, ...]:
            raise exc

        async def scenario() -> HostImportLocalDoneFrame:
            host = TunnelPair().host
            recorder = RecordingWs()
            with mock.patch(
                "omnigent.session_import.local.list_recent_local_session_ids", _recent
            ):
                await host._handle_import_local(
                    recorder.as_ws(),
                    HostImportLocalFrame(request_id="r", source="claude", limit=5),
                )
            (done,) = [
                f
                for f in map(decode_host_frame, recorder.sent)
                if isinstance(f, HostImportLocalDoneFrame)
            ]
            return done

        return asyncio.run(scenario())

    def test_listing_failure_does_not_leak_local_paths(self) -> None:
        with self.assertLogs(host_connect._logger.name, level="ERROR"):
            done = self._done_after_listing_raises(
                PermissionError("/Users/alice/secret/.claude/projects")
            )
        assert done.error == "Claude Code sessions could not be listed on this machine."

    def test_missing_sqlite_text_still_reaches_the_server(self) -> None:
        with self.assertLogs(host_connect._logger.name, level="ERROR"):
            done = self._done_after_listing_raises(
                ModuleNotFoundError("No module named '_sqlite3'")
            )
        assert done.error is not None and "_sqlite3" in done.error


class ProgressFrameDecodeTest(unittest.TestCase):
    def test_bool_or_negative_total_reads_as_unknown(self) -> None:
        base = {"kind": "host.import_local_progress", "request_id": "r", "done": 1}
        for bad in (True, -1):
            frame = decode_host_frame(json.dumps({**base, "total": bad}))
            assert isinstance(frame, HostImportLocalProgressFrame) and frame.total is None
        frame = decode_host_frame(json.dumps({**base, "total": 4}))
        assert isinstance(frame, HostImportLocalProgressFrame) and frame.total == 4


if __name__ == "__main__":
    unittest.main()
