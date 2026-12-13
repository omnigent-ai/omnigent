"""Host-side liveness of a local-session import: heartbeats only for a server that asked,
a cancel frame stops the read, and an oversized session fails alone on a legacy server.
"""

from __future__ import annotations

import asyncio
import json
import unittest

from omnigent.host import connect as host_connect
from omnigent.host import frames as host_frames
from omnigent.host.frames import (
    HostImportedLocalSession,
    HostImportLocalByIdFrame,
    HostImportLocalCancelFrame,
    HostImportLocalDoneFrame,
    HostImportLocalFrame,
    HostImportLocalProgressFrame,
    HostImportLocalSessionChunkFrame,
    HostImportLocalSessionFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.session_import.errors import ImportErrorCode
from tests._helpers.import_host_harness import (
    ImportPatchTestCase,
    RecordingWs,
    TunnelPair,
    local_session,
    patch_local_sessions,
)


class HostLivenessTest(ImportPatchTestCase):
    def test_host_omits_heartbeats_for_a_server_that_did_not_ask(self) -> None:
        async def scenario() -> None:
            host = TunnelPair().host
            recorder = RecordingWs()
            sent = recorder.sent

            with patch_local_sessions({"s0": local_session("s0")}):
                await host._handle_import_local(
                    recorder.as_ws(), HostImportLocalFrame(request_id="r", source="all", limit=5)
                )
            kinds = [json.loads(text)["kind"] for text in sent]
            assert kinds == ["host.import_local_session", "host.import_local_done"]

        asyncio.run(scenario())

    def test_heartbeats_cover_a_slow_read(self) -> None:
        self.setattr(host_connect, "_IMPORT_PROGRESS_INTERVAL_S", 0.05)

        async def scenario() -> None:
            host = TunnelPair().host
            recorder = RecordingWs()
            sent = recorder.sent

            with patch_local_sessions({"s0": local_session("s0")}, load_delay_s=0.4):
                await host._handle_import_local(
                    recorder.as_ws(),
                    HostImportLocalFrame(request_id="r", source="all", limit=5, progress=True),
                )
            beats = [
                f
                for f in map(decode_host_frame, sent)
                if isinstance(f, HostImportLocalProgressFrame)
            ]
            assert len(beats) >= 4  # start, post-enumeration, and several during the 0.4 s read

        asyncio.run(scenario())

    def test_legacy_host_ignores_the_cancel_frame(self) -> None:
        async def scenario() -> None:
            host = TunnelPair().host
            recorder = RecordingWs()
            sent = recorder.sent

            # The cancel kind decodes on this build; an older build drops it the same
            # way it drops this unknown kind.
            await host._handle_raw_message(
                recorder.as_ws(),
                json.dumps({"kind": "host.import_local_future", "request_id": "r"}),
            )
            await host._handle_raw_message(
                recorder.as_ws(), encode_host_frame(HostImportLocalCancelFrame(request_id="nope"))
            )
            assert sent == []

        asyncio.run(scenario())

    def test_request_frames_round_trip_and_tolerate_legacy_payloads(self) -> None:
        new = HostImportLocalFrame(
            request_id="r", source="all", limit=5, progress=True, allow_session_chunks=True
        )
        assert decode_host_frame(encode_host_frame(new)) == new
        by_id = HostImportLocalByIdFrame(
            request_id="r",
            source="codex",
            session_id="s",
            progress=True,
            allow_session_chunks=True,
        )
        assert decode_host_frame(encode_host_frame(by_id)) == by_id
        # A legacy server's request has neither field: the host keeps the old protocol.
        legacy = decode_host_frame(
            json.dumps(
                {"kind": "host.import_local", "request_id": "r", "source": "all", "limit": 5}
            )
        )
        assert legacy == HostImportLocalFrame(request_id="r", source="all", limit=5)
        # A malformed capability is a malformed frame (the host logs and drops it),
        # never a crash or a silently different protocol.
        for field in ("progress", "allow_session_chunks"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                decode_host_frame(
                    json.dumps(
                        {
                            "kind": "host.import_local",
                            "request_id": "r",
                            "source": "all",
                            "limit": 5,
                            field: "yes",
                        }
                    )
                )
        # A whole-session frame keeps the shape a legacy server always parsed.
        session = HostImportLocalSessionFrame(
            request_id="r",
            total=1,
            session=HostImportedLocalSession(external_session_id="s", workspace=None, items=[]),
        )
        assert set(json.loads(encode_host_frame(session))) == {
            "kind",
            "request_id",
            "total",
            "session",
        }
        progress = HostImportLocalProgressFrame(request_id="r", done=2, total=None)
        assert decode_host_frame(encode_host_frame(progress)) == progress
        done = HostImportLocalDoneFrame(request_id="r", status="ok")
        assert decode_host_frame(encode_host_frame(done)) == done

    def test_oversized_session_without_chunk_support_fails_alone(self) -> None:
        # A legacy server never negotiates chunks; this host must not send a frame
        # the tunnel would reject (closing it for the whole batch).
        self.setattr(host_frames, "RUNNER_TUNNEL_MAX_MESSAGE_BYTES", 2048)

        async def scenario() -> None:
            host = TunnelPair().host
            recorder = RecordingWs()
            sent = recorder.sent

            sessions = {
                "big": local_session("big", items=40, text="y" * 200),
                "small": local_session("small"),
            }
            with patch_local_sessions(sessions):
                await host._handle_import_local(
                    recorder.as_ws(), HostImportLocalFrame(request_id="r", source="all", limit=5)
                )
            frames = [decode_host_frame(text) for text in sent]
            assert not [f for f in frames if isinstance(f, HostImportLocalSessionChunkFrame)]
            assert [
                f.session.external_session_id
                for f in frames
                if isinstance(f, HostImportLocalSessionFrame)
            ] == ["small"]
            (done,) = [f for f in frames if isinstance(f, HostImportLocalDoneFrame)]
            (failure,) = done.failures
            assert failure["external_session_id"] == "big"
            assert failure["code"] == ImportErrorCode.SESSION_TOO_LARGE
            assert "Upgrade the server" in str(failure["reason"])

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
