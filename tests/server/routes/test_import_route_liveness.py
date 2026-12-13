"""Server-side liveness of a local-session import: a host that drops, goes silent, or
stalls ends the stream with its machine's name and the batch's progress. Chunked
sessions are reassembled here.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import unittest
from typing import Any, cast
from unittest import mock

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.host import connect as host_connect
from omnigent.host import frames as host_frames
from omnigent.host.frames import (
    HostHelloFrame,
    HostImportedLocalSession,
    HostImportLocalCancelFrame,
    HostImportLocalDoneFrame,
    HostImportLocalFrame,
    HostImportLocalProgressFrame,
    HostImportLocalSessionChunkFrame,
    HostImportLocalSessionFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.server.host_registry import HostRegistry, WebSocketLike
from omnigent.server.routes import host_tunnel
from omnigent.server.routes import imports as imports_module
from omnigent.session_import.errors import ImportErrorCode, LocalImportError
from tests._helpers.import_host_harness import (
    HOST_ID,
    FakeConversationStore,
    ImportPatchTestCase,
    TunnelPair,
    client,
    host_record,
    imports_app,
    local_session,
    ndjson,
    patch_local_sessions,
)


def _stream_body(**overrides: Any) -> dict[str, Any]:
    return {"host_id": HOST_ID, "source": "all", "limit": 10, **overrides}


async def _stream(app: Any, **body: Any) -> list[dict[str, Any]]:
    async with client(app) as http:
        response = await http.post("/v1/imports/local/stream", json=_stream_body(**body))
    assert response.status_code == 200, response.text
    return ndjson(response)


def _chunk_frames(
    request_id: str, session_id: str, *, parts: int
) -> list[HostImportLocalSessionChunkFrame]:
    """One session's JSON sliced into ``parts`` chunk frames, as a chunking host sends it."""
    session = HostImportedLocalSession(
        external_session_id=session_id,
        workspace="/repo",
        items=[
            {
                "type": "message",
                "response_id": f"r{i}",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"{session_id} {i}"}],
                },
            }
            for i in range(parts)
        ],
        source="claude",
    )
    text = json.dumps(host_frames._imported_local_session_payload(session))
    size = -(-len(text) // parts)
    slices = [text[i * size : (i + 1) * size] for i in range(parts)]
    return [
        HostImportLocalSessionChunkFrame(
            request_id=request_id, total=2, seq=seq, last=seq == parts - 1, data=data
        )
        for seq, data in enumerate(slices)
    ]


async def _stream_chunk_script(script: list[tuple[str, int]]) -> dict[str, Any]:
    """Send scripted chunk frames through the real tunnel receive loop; return ``done``.

    Each ``(session, seq)`` entry sends that slice of a four-slice session
    (``seq`` -1 sends a whole one-frame session), then the host's done frame.
    """
    pair = TunnelPair()
    store = FakeConversationStore()
    app = imports_app(store, host_registry=pair.registry, host=host_record())

    async def scripted_host() -> None:
        outbound = await pair.conn.outbound_queue.get()
        request = decode_host_frame(outbound.data if outbound is not None else "")
        assert isinstance(request, HostImportLocalFrame) and request.allow_session_chunks
        request_id = request.request_id
        for session_id, seq in script:
            if seq < 0:
                whole = HostImportedLocalSession(
                    external_session_id=session_id, workspace="/repo", items=[], source="claude"
                )
                frame: Any = HostImportLocalSessionFrame(
                    request_id=request_id, total=2, session=whole
                )
            else:
                frame = _chunk_frames(request_id, session_id, parts=4)[seq]
            await pair.server_ws.inbound.put(encode_host_frame(frame))
        await pair.server_ws.inbound.put(
            encode_host_frame(HostImportLocalDoneFrame(request_id=request_id, status="ok"))
        )

    receive = asyncio.create_task(
        host_tunnel._receive_loop(
            cast(Any, pair.server_ws),
            pair.conn,
            HOST_ID,
            cast(Any, None),
            pair.registry,
            None,
            None,
            None,
        )
    )
    host = asyncio.create_task(scripted_host())
    try:
        events = await _stream(app)
    finally:
        receive.cancel()
        host.cancel()
    done = events[-1]
    assert done["event"] == "done"
    return {
        "imported": sorted(ext for ext in store.external),
        "failed": done["failed"],
        "failures": len(done.get("failures") or []),
    }


def _error_event(events: list[dict[str, Any]]) -> dict[str, Any]:
    (error,) = [e for e in events if e["event"] == "error"]
    assert events[-1]["event"] == "done"
    return error


class HostLivenessTest(ImportPatchTestCase):
    # ── host_offline names the machine ───────────────────────────────────────────

    def test_offline_host_409_names_machine_and_last_seen(self) -> None:
        for age_s, expected in [
            (600, "is offline (last seen 10 min ago)"),
            (20, "isn't connected right now"),
        ]:
            with self.subTest(age_s=age_s):
                asyncio.run(self._offline_scenario(age_s, expected))

    async def _offline_scenario(self, age_s: int, expected: str) -> None:
        app = imports_app(
            FakeConversationStore(),
            host_registry=HostRegistry(),
            host=host_record(name="studio-mac", age_s=age_s),
        )
        async with client(app) as http:
            response = await http.post("/v1/imports/local/stream", json=_stream_body())
        assert response.status_code == 409
        error = response.json()["error"]
        # Old clients key on the global code; new ones on import_code.
        assert error["code"] == ErrorCode.CONFLICT
        assert error["import_code"] == ImportErrorCode.HOST_OFFLINE
        assert error["retryable"] is True
        assert error["host_name"] == "studio-mac"
        assert abs(error["last_seen_seconds"] - age_s) <= 2
        assert "studio-mac" in error["message"] and expected in error["message"]

    # ── Disconnects end the stream immediately ───────────────────────────────────

    def test_registry_aborts_pending_imports_on_deregister_and_replace(self) -> None:
        async def scenario() -> None:
            registry = HostRegistry()
            hello = HostHelloFrame(version="0", frame_protocol_version=1, name="laptop")
            # These registry tests exchange frames through queues without a real tunnel.
            first = registry.register(
                HOST_ID,
                ws=mock.create_autospec(WebSocketLike, instance=True),
                hello=hello,
                owner=None,
                workspace_id=0,
            )
            queue: asyncio.Queue[Any] = asyncio.Queue()
            first.pending_import_local["r1"] = queue
            second = registry.register(
                HOST_ID,
                ws=mock.create_autospec(WebSocketLike, instance=True),
                hello=hello,
                owner=None,
                workspace_id=0,
            )
            assert queue.get_nowait() == ("disconnected", {})
            queue2: asyncio.Queue[Any] = asyncio.Queue()
            second.pending_import_local["r2"] = queue2
            assert registry.deregister(HOST_ID, workspace_id=0, conn=second)
            assert queue2.get_nowait() == ("disconnected", {})

        asyncio.run(scenario())

    def test_host_disconnect_mid_batch_reports_progress_and_stops(self) -> None:
        async def scenario() -> None:
            store = FakeConversationStore()
            sessions = {f"s{i}": local_session(f"s{i}") for i in range(3)}
            pair = TunnelPair(host_name="studio-mac")
            app = imports_app(
                store, host_registry=pair.registry, host=host_record(name="studio-mac")
            )
            imported_one = asyncio.Event()
            disconnected_at: list[float] = []

            def on_append(_conversation_id: str, _items: list[Any]) -> None:
                if not imported_one.is_set():
                    imported_one.set()
                    disconnected_at.append(time.monotonic())
                    pair.registry.deregister(HOST_ID, workspace_id=0, conn=pair.conn)

            store.on_append = on_append
            with patch_local_sessions(sessions, load_delay_s=0.05):
                async with pair:
                    events = await _stream(app)
            # Ends right away, not after the 60 s per-frame timeout.
            assert time.monotonic() - disconnected_at[0] < 1.0
            error = _error_event(events)
            assert error["code"] == ImportErrorCode.HOST_DISCONNECTED
            assert error["retryable"] is True
            # Sessions that reached the server before the drop are still persisted.
            imported = events[-1]["imported"]
            assert 1 <= imported < 3
            assert [e["event"] for e in events].count("session") == imported
            assert "studio-mac" in error["message"]
            assert f"disconnected after {imported} of 3 sessions" in error["message"]
            # Machine-readable context rides on the event for the UI.
            assert (error["host_name"], error["processed"], error["imported"], error["total"]) == (
                "studio-mac",
                imported,
                imported,
                3,
            )

        asyncio.run(scenario())

    # ── A silent registered tunnel fails fast ────────────────────────────────────

    def test_silent_tunnel_is_unreachable_before_any_wait(self) -> None:
        async def scenario() -> None:
            pair = TunnelPair()
            pair.conn.last_frame_at = time.time() - 200  # 60 s pings: dead for > 1.5 intervals
            app = imports_app(
                FakeConversationStore(),
                host_registry=pair.registry,
                host=host_record(),
                ping_interval_s=60.0,
            )
            events = await _stream(app)
            error = _error_event(events)
            assert error["code"] == ImportErrorCode.HOST_UNREACHABLE
            assert "isn't responding" in error["message"]
            assert pair.conn.outbound_queue.empty()  # no import request was sent

        asyncio.run(scenario())

    def test_recently_heard_tunnel_is_not_flagged(self) -> None:
        async def scenario() -> None:
            pair = TunnelPair()
            pair.conn.last_frame_at = time.time() - 70  # within 1.5 x 60 s
            app = imports_app(
                FakeConversationStore(),
                host_registry=pair.registry,
                host=host_record(),
                ping_interval_s=60.0,
            )
            with patch_local_sessions({"s0": local_session("s0")}):
                async with pair:
                    events = await _stream(app)
            assert events[-1] == {**events[-1], "event": "done", "imported": 1, "failed": 0}

        asyncio.run(scenario())

    # ── Heartbeats, progress events, stall detection ─────────────────────────────

    def test_progress_events_report_done_of_total(self) -> None:
        # Progress is the gated path: with the import_progress flag on, a host that
        # understands it reports progress, and a legacy host sends nothing.
        self.setattr(imports_module, "import_progress_enabled", lambda: True)
        self.setattr(host_tunnel, "import_progress_enabled", lambda: True)
        for legacy_host in (False, True):
            with self.subTest(legacy_host=legacy_host):
                asyncio.run(self._progress_scenario(legacy_host))

    def test_progress_and_heartbeats_stay_off_while_the_flag_is_off(self) -> None:
        # The default. The gate is read once per import request; if it is removed,
        # the count is 0 and the request asks the host for progress.
        gate = mock.Mock(wraps=imports_module.import_progress_enabled)
        self.setattr(imports_module, "import_progress_enabled", gate)
        sessions = {f"s{i}": local_session(f"s{i}") for i in range(3)}
        pair = TunnelPair()
        app = imports_app(FakeConversationStore(), host_registry=pair.registry, host=host_record())
        with patch_local_sessions(sessions):

            async def scenario() -> list[dict[str, Any]]:
                async with pair:
                    return await _stream(app)

            events = asyncio.run(scenario())
        assert gate.call_count == 1
        (request,) = [f for f in pair.to_host if isinstance(f, HostImportLocalFrame)]
        assert request.progress is False
        # The host sends no progress frames; the server's own per-session tally
        # still streams, and costs the host nothing.
        assert not [f for f in pair.host_frames() if isinstance(f, HostImportLocalProgressFrame)]
        # Nothing to stop, and the gate is not read again per frame while off.
        assert not [
            f for f in pair.to_host if isinstance(f, host_frames.HostImportLocalProgressStopFrame)
        ]
        assert events[-1]["imported"] == 3

    def test_turning_progress_off_mid_import_stops_the_host_heartbeats(self) -> None:
        # The gate is read per request and again as each progress frame reaches the tunnel,
        # so the stop does not wait for a save slot. Here the first save is held in storage
        # while the host reads the next transcript: the host must stop its heartbeats during
        # that read, before the save is released, and the import still finishes.
        self.setattr(host_connect, "_IMPORT_PROGRESS_INTERVAL_S", 0.02)
        gate = {"on": True}
        self.setattr(imports_module, "import_progress_enabled", lambda: gate["on"])
        self.setattr(host_tunnel, "import_progress_enabled", lambda: gate["on"])
        sessions = {f"s{i}": local_session(f"s{i}") for i in range(3)}
        store = FakeConversationStore()
        held = threading.Event()
        release = threading.Event()
        # The host sends the oldest session first, so s2 is the first save.
        first = imports_module._import_conversation_id("claude", "s2")

        def hold_first_save(conversation_id: str, _items: list[Any]) -> None:
            if conversation_id == first:
                held.set()
                release.wait(timeout=10)

        store.on_append = hold_first_save
        pair = TunnelPair()
        app = imports_app(store, host_registry=pair.registry, host=host_record())

        def host_progress_frames() -> int:
            return sum(isinstance(f, HostImportLocalProgressFrame) for f in pair.host_frames())

        def stops_sent() -> int:
            return sum(
                isinstance(f, host_frames.HostImportLocalProgressStopFrame) for f in pair.to_host
            )

        async def wait_for(predicate: Any) -> None:
            deadline = time.monotonic() + 5.0
            while not predicate():
                assert time.monotonic() < deadline, "condition not reached"
                await asyncio.sleep(0.01)

        async def scenario() -> tuple[int, int, list[dict[str, Any]]]:
            with patch_local_sessions(sessions, load_delay_s=1.0):
                async with pair:
                    running = asyncio.ensure_future(_stream(app))
                    await wait_for(held.is_set)
                    gate["on"] = False
                    await wait_for(lambda: stops_sent() == 1)
                    await asyncio.sleep(0.1)  # the host may still have frames in flight
                    stopped_by = host_progress_frames()
                    await asyncio.sleep(0.2)  # the host is still reading the second transcript
                    final = host_progress_frames()
                    release.set()
                    events = await running
                    return stopped_by, final, events

        stopped_by, final, events = asyncio.run(scenario())
        assert final == stopped_by
        assert stops_sent() == 1
        assert events[-1]["imported"] == 3

    async def _progress_scenario(self, legacy_host: bool) -> None:
        sessions = {f"s{i}": local_session(f"s{i}") for i in range(3)}
        pair = TunnelPair(legacy_host=legacy_host)
        app = imports_app(FakeConversationStore(), host_registry=pair.registry, host=host_record())
        with patch_local_sessions(sessions):
            async with pair:
                events = await _stream(app)
        progress = [e for e in events if e["event"] == "progress"]
        assert progress[-1] == {"event": "progress", "done": 3, "total": 3}
        assert [p["done"] for p in progress] == sorted(p["done"] for p in progress)
        assert events[-1]["imported"] == 3
        sent_progress = [
            f for f in pair.host_frames() if isinstance(f, HostImportLocalProgressFrame)
        ]
        # Only a host that saw the server ask for heartbeats sends them.
        assert bool(sent_progress) is (not legacy_host)

    def test_heartbeats_do_not_shorten_the_frame_timeout(self) -> None:
        # A heartbeat can't overtake a multi-MiB session frame in transit, so a
        # host that has sent one keeps the full per-frame timeout.
        assert not hasattr(imports_module, "_HOST_IMPORT_HEARTBEAT_TIMEOUT_S")
        self.setattr(imports_module, "_HOST_IMPORT_TIMEOUT_S", 0.6)

        async def scenario() -> None:
            registry = HostRegistry()
            hello = HostHelloFrame(version="0", frame_protocol_version=1, name="laptop")
            conn = registry.register(
                HOST_ID,
                ws=mock.create_autospec(WebSocketLike, instance=True),
                hello=hello,
                owner=None,
                workspace_id=0,
            )

            async def fake_host() -> None:
                await conn.outbound_queue.get()
                (queue,) = conn.pending_import_local.values()
                queue.put_nowait(("progress", {"done": 0, "total": 5}))  # then goes silent

            task = asyncio.create_task(fake_host())
            started = time.monotonic()
            with self.assertRaises(LocalImportError) as raised:
                async for _ in imports_module._stream_local_sessions_from_host(
                    host_registry=registry, host_conn=conn, source="all", limit=5
                ):
                    pass
            await task
            assert raised.exception.import_code == ImportErrorCode.HOST_UNRESPONSIVE
            assert time.monotonic() - started >= 0.55

        asyncio.run(scenario())

    def test_legacy_host_stall_keeps_the_original_timeout(self) -> None:
        self.setattr(imports_module, "_HOST_IMPORT_TIMEOUT_S", 0.3)

        async def scenario() -> None:
            store = FakeConversationStore()
            pair = TunnelPair(legacy_host=True)
            app = imports_app(
                store, host_registry=pair.registry, host=host_record(name="studio-mac")
            )
            with patch_local_sessions(
                {"s0": local_session("s0"), "s1": local_session("s1")}, load_delay_s=1.0
            ):
                async with pair:
                    events = await _stream(app)
            error = _error_event(events)
            assert error["code"] == ImportErrorCode.HOST_UNRESPONSIVE
            assert "stopped responding" in error["message"]

        asyncio.run(scenario())

    # ── Whole-stream deadline and cancel ─────────────────────────────────────────

    def test_deadline_stops_host_and_says_how_to_continue(self) -> None:
        self.setattr(imports_module, "_LOCAL_IMPORT_STREAM_DEADLINE_S", 0.5)

        async def scenario() -> None:
            sessions = {f"s{i}": local_session(f"s{i}") for i in range(20)}
            pair = TunnelPair()
            app = imports_app(
                FakeConversationStore(), host_registry=pair.registry, host=host_record()
            )
            with patch_local_sessions(sessions, load_delay_s=0.1):
                async with pair:
                    events = await _stream(app, limit=20)
                    await asyncio.sleep(0.2)
                    assert not pair.host._import_tasks  # the cancel frame stopped the host
            error = _error_event(events)
            assert error["code"] == ImportErrorCode.TIME_LIMIT_REACHED
            assert error["retryable"] is True
            imported = events[-1]["imported"]
            assert 0 < imported < 20
            assert f"Imported {imported} of 20 before the time limit" in error["message"]
            assert pair.cancel_frames()

        asyncio.run(scenario())

    def test_buffered_route_reports_time_limit_as_503(self) -> None:
        self.setattr(imports_module, "_LOCAL_IMPORT_STREAM_DEADLINE_S", 0.3)

        async def scenario() -> None:
            sessions = {f"s{i}": local_session(f"s{i}") for i in range(20)}
            pair = TunnelPair()
            app = imports_app(
                FakeConversationStore(), host_registry=pair.registry, host=host_record()
            )
            with patch_local_sessions(sessions, load_delay_s=0.1):
                async with pair:
                    async with client(app) as http:
                        response = await http.post(
                            "/v1/imports/local", json=_stream_body(limit=20)
                        )
            assert response.status_code == 503
            error = response.json()["error"]
            assert error["import_code"] == ImportErrorCode.TIME_LIMIT_REACHED
            assert error["error_id"].startswith("err_")
            assert error["imported"] >= 1 and error["total"] == 20

        asyncio.run(scenario())

    def test_closing_the_stream_early_cancels_the_host_import(self) -> None:
        async def scenario() -> None:
            registry = HostRegistry()
            hello = HostHelloFrame(version="0", frame_protocol_version=1, name="laptop")
            conn = registry.register(
                HOST_ID,
                ws=mock.create_autospec(WebSocketLike, instance=True),
                hello=hello,
                owner=None,
                workspace_id=0,
            )

            async def fake_host() -> None:
                await conn.outbound_queue.get()
                (queue,) = conn.pending_import_local.values()
                queue.put_nowait(
                    ("session", {"external_session_id": "s0", "items": [], "total": 9})
                )

            task = asyncio.create_task(fake_host())
            stream = imports_module._stream_local_sessions_from_host(
                host_registry=registry, host_conn=conn, source="all", limit=9
            )
            await stream.__anext__()
            await cast(Any, stream).aclose()  # what Starlette does when the client goes away
            await task
            sent_text = conn.outbound_queue.get_nowait()
            assert sent_text is not None
            cancel = decode_host_frame(sent_text.data)
            assert isinstance(cancel, HostImportLocalCancelFrame)
            assert conn.pending_import_local == {}

        asyncio.run(scenario())

    # ── Oversized sessions over chunk frames ─────────────────────────────────────

    def test_large_session_is_chunked_and_reassembled(self) -> None:
        self.setattr(host_frames, "IMPORT_SESSION_CHUNK_CHARS", 4096)

        async def scenario() -> None:
            store = FakeConversationStore()
            pair = TunnelPair()
            app = imports_app(store, host_registry=pair.registry, host=host_record())
            big = local_session("big", items=60, text="x" * 200)
            with patch_local_sessions({"big": big, "small": local_session("small")}):
                async with pair:
                    events = await _stream(app)
            assert events[-1]["imported"] == 2 and events[-1]["failed"] == 0
            chunks = [
                f for f in pair.host_frames() if isinstance(f, HostImportLocalSessionChunkFrame)
            ]
            assert len(chunks) > 1
            assert all(len(f.data) <= 4096 for f in chunks)
            assert [f.seq for f in chunks] == list(range(len(chunks))) and chunks[-1].last
            (big_id,) = [cid for ext, cid in store.external.items() if ext == "big"]
            assert [cast(Any, item.data).content[0]["text"] for item in store.items[big_id]] == [
                cast(Any, item.data).content[0]["text"] for item in big.items
            ]

        asyncio.run(scenario())

    def test_chunk_sequences_fail_a_broken_session_once(self) -> None:
        cases: dict[str, tuple[list[tuple[str, int]], list[str], int]] = {
            # (session, seq) slices of 4-slice sessions (-1 = a whole one-frame
            # session) -> (sessions imported, sessions failed)
            "in order": ([("a", 0), ("a", 1), ("a", 2), ("a", 3)], ["a"], 0),
            "gap": ([("a", 0), ("a", 2), ("a", 3)], [], 1),
            "out of order": ([("a", 0), ("a", 2), ("a", 1), ("a", 3)], [], 1),
            "duplicate": ([("a", 0), ("a", 1), ("a", 1), ("a", 2), ("a", 3)], [], 1),
            "first slice missing": ([("a", 1), ("a", 2), ("a", 3)], [], 1),
            "missing last, next session": (
                [("a", 0), ("a", 1), ("a", 2), ("b", 0), ("b", 1), ("b", 2), ("b", 3)],
                ["b"],
                1,
            ),
            "gap, then next session": (
                [("a", 0), ("a", 2), ("b", 0), ("b", 1), ("b", 2), ("b", 3)],
                ["b"],
                1,
            ),
            "missing last, then whole session": ([("a", 0), ("b", -1)], ["b"], 1),
            "missing last at end": ([("a", 0), ("a", 1), ("a", 2)], [], 1),
        }
        for label, (script, imported, failed) in cases.items():
            with self.subTest(case=label):
                result = asyncio.run(_stream_chunk_script(script))
                assert result["imported"] == imported
                assert result["failed"] == failed
                assert result["failures"] == failed

    def test_classified_errors_keep_the_global_code(self) -> None:
        error = LocalImportError(
            "x",
            import_code=ImportErrorCode.TIME_LIMIT_REACHED,
            code=ErrorCode.INTERNAL_ERROR,
            http_status=503,
        )
        assert isinstance(error, OmnigentError)
        assert error.http_status == 503
        assert error.details == {"import_code": "time_limit_reached", "retryable": True}
        with mock.patch.object(imports_module, "_logger"):
            report = imports_module._record_local_import_failure(error)
        assert (report.import_code, report.message, report.retryable) == (
            "time_limit_reached",
            "x",
            True,
        )


if __name__ == "__main__":
    unittest.main()
