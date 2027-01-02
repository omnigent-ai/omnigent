"""A host whose session listing fails says so with a classified message and no paths.

The listing error's text can name local paths, so the host sends a fixed message and
an import code. Only a missing SQLite module is named in the text, since the server
needs it to say how to fix the machine.
"""

from __future__ import annotations

import asyncio
from unittest import mock

from omnigent.host import connect as host_connect
from omnigent.host.frames import (
    HostImportLocalDoneFrame,
    HostImportLocalFrame,
    decode_host_frame,
)
from omnigent.session_import.errors import ImportErrorCode
from tests._helpers.import_host_harness import ImportPatchTestCase, RecordingWs, TunnelPair


class HostListingFailureTest(ImportPatchTestCase):
    def _done_after_listing_raises(self, exc: BaseException) -> HostImportLocalDoneFrame:
        def _recent(*_args: object, **_kwargs: object) -> list[tuple[str, str]]:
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
        assert done.import_code == ImportErrorCode.HOST_READ_FAILED
        assert "/Users/alice" not in (done.error or "")

    def test_missing_sqlite_text_still_reaches_the_server(self) -> None:
        with self.assertLogs(host_connect._logger.name, level="ERROR"):
            done = self._done_after_listing_raises(
                ModuleNotFoundError("No module named '_sqlite3'")
            )
        assert done.import_code == ImportErrorCode.HOST_PYTHON_MISSING_SQLITE
        assert done.error is not None and "_sqlite3" in done.error
