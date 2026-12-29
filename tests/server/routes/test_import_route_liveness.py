"""Server-side liveness of a local-session import: a host that drops, goes silent, or
stalls ends the stream with its machine's name and the batch's progress.
"""

from __future__ import annotations

import asyncio
import threading
import time
import unittest
from typing import Any
from unittest import mock

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.host.frames import HostHelloFrame
from omnigent.server.host_registry import HostRegistry, WebSocketLike
from omnigent.server.routes import _host_launch
from omnigent.server.routes import imports as imports_module
from omnigent.session_import.errors import ImportErrorCode, LocalImportError
from tests._helpers.import_host_harness import (
    HOST_ID,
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


def _error_event(events: list[dict[str, Any]]) -> dict[str, Any]:
    (error,) = [e for e in events if e["event"] == "error"]
    assert events[-1]["event"] == "done"
    return error


class HostLivenessTest(ImportPatchTestCase):
    # ── one liveness window ─────────────────────────────────────────────────────

    def test_absent_host_uses_the_configured_liveness_window(self) -> None:
        # Heartbeat 120 s ago: stale under the 90 s module default, live under a
        # configured 180 s window, so a sharded deployment must re-address, not 409.
        host = host_record(age_s=120)
        assert _host_launch.host_absent_error(host, sharded=True).code == ErrorCode.CONFLICT
        self.setattr(_host_launch, "_host_liveness_ttl_resolver", None)
        _host_launch.configure_host_liveness_ttl(lambda: 180.0)
        assert _host_launch.host_liveness_ttl_s() == 180
        assert _host_launch.host_absent_error(host, sharded=True).code == ErrorCode.WRONG_REPLICA
        _host_launch.configure_host_liveness_ttl(None)
        assert _host_launch.host_liveness_ttl_s() is None
        assert _host_launch.host_absent_error(host, sharded=True).code == ErrorCode.CONFLICT

    def test_a_bad_liveness_hook_falls_back_to_the_default_window(self) -> None:
        # The module reader validates the hook as the other readers do: one that
        # raises, or returns NaN or a non-positive value, counts as unset. A host heard
        # 120 s ago is then stale under the 90 s default, so the import answers 409.
        def raising() -> float:
            raise RuntimeError("hook failed")

        host = host_record(age_s=120)
        for name, hook in (
            ("raises", raising),
            ("nan", lambda: float("nan")),
            ("zero", lambda: 0.0),
        ):
            with self.subTest(name):
                _host_launch.configure_host_liveness_ttl(hook)
                try:
                    with self.assertLogs(_host_launch._logger, "WARNING"):
                        assert _host_launch.host_liveness_ttl_s() is None
                        assert (
                            _host_launch.host_absent_error(host, sharded=True).code
                            == ErrorCode.CONFLICT
                        )
                    asyncio.run(self._offline_scenario(120, "is offline (last seen 2 min ago)"))
                finally:
                    _host_launch.configure_host_liveness_ttl(None)

    def test_live_host_on_another_replica_still_wrong_replica(self) -> None:
        # Stored 120 s ago: live under the configured 180 s window, so a sharded
        # replica without the host's tunnel re-addresses the client.
        _host_launch.configure_host_sharding(True)
        self.addCleanup(_host_launch.configure_host_sharding, False)
        _host_launch.configure_host_liveness_ttl(lambda: 180.0)
        self.addCleanup(_host_launch.configure_host_liveness_ttl, None)

        async def scenario() -> None:
            app = imports_app(
                self.new_store(),
                host_registry=HostRegistry(),
                host_store=self.stores.host_store(age_s=120),
            )
            async with client(app) as http:
                response = await http.post("/v1/imports/local/stream", json=_stream_body())
            assert response.status_code == 400
            assert response.json()["error"]["code"] == ErrorCode.WRONG_REPLICA

        asyncio.run(scenario())

    # ── host_offline names the machine ───────────────────────────────────────────

    def test_offline_host_409_names_machine_and_last_seen(self) -> None:
        for age_s, window_s, expected in [
            (600, None, "is offline (last seen 10 min ago)"),
            (20, None, "isn't connected right now"),
            (120, None, "is offline (last seen 2 min ago)"),
            # A configured window decides, as the host list's does.
            (120, 180.0, "isn't connected right now"),
        ]:
            with self.subTest(age_s=age_s, window_s=window_s):
                _host_launch.configure_host_liveness_ttl(
                    None if window_s is None else (lambda w=window_s: w)
                )
                try:
                    asyncio.run(self._offline_scenario(age_s, expected))
                finally:
                    _host_launch.configure_host_liveness_ttl(None)

    async def _offline_scenario(self, age_s: int, expected: str) -> None:
        store = self.new_store()
        before_stamp = int(time.time())
        host_store = self.stores.host_store(name="studio-mac", age_s=age_s)
        app = imports_app(
            store,
            host_registry=HostRegistry(),
            host_store=host_store,
        )
        async with client(app) as http:
            response = await http.post("/v1/imports/local/stream", json=_stream_body())
            after_response = int(time.time())
        assert response.status_code == 409
        error = response.json()["error"]
        # Old clients key on the global code; new ones on import_code.
        assert error["code"] == ErrorCode.CONFLICT
        assert error["import_code"] == ImportErrorCode.HOST_OFFLINE
        assert error["retryable"] is True
        assert error["host_name"] == "studio-mac"
        assert age_s <= error["last_seen_seconds"] <= age_s + (after_response - before_stamp)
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
            store = self.new_store()
            sessions = {f"s{i}": local_session(f"s{i}") for i in range(3)}
            pair = TunnelPair(host_name="studio-mac")
            app = imports_app(
                store, host_registry=pair.registry, host=host_record(name="studio-mac")
            )
            imported_one = asyncio.Event()
            disconnected_at: list[float] = []
            loads: list[str] = []
            host_dropped = threading.Event()

            def hold_after_first_load(session_id: str) -> None:
                # Later reads wait for the drop, so the host can't send every session
                # and its done frame before a slow first import reaches the disconnect.
                loads.append(session_id)
                if len(loads) > 1:
                    host_dropped.wait(timeout=10)

            def on_append(_conversation_id: str, _items: list[Any]) -> None:
                if not imported_one.is_set():
                    imported_one.set()
                    disconnected_at.append(time.monotonic())
                    pair.registry.deregister(HOST_ID, workspace_id=0, conn=pair.conn)
                    host_dropped.set()

            store.on_append = on_append
            with patch_local_sessions(
                sessions, load_delay_s=0.05, before_load=hold_after_first_load
            ):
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

    def test_buffered_import_cut_off_by_its_host_answers_500_and_keeps_its_sessions(
        self,
    ) -> None:
        def deregister(pair: TunnelPair) -> None:
            pair.registry.deregister(HOST_ID, workspace_id=0, conn=pair.conn)

        def replace(pair: TunnelPair) -> None:
            pair.registry.register(
                HOST_ID,
                ws=mock.create_autospec(WebSocketLike, instance=True),
                hello=HostHelloFrame(version="0", frame_protocol_version=1, name="laptop"),
                owner=None,
                workspace_id=0,
            )

        for name, cut_off in (("deregister", deregister), ("replace", replace)):
            with self.subTest(name):
                store = self.new_store()
                ids = [f"{name}-{i}" for i in range(3)]

                async def scenario(
                    cut_off: Any = cut_off, ids: list[str] = ids, store: Any = store
                ) -> Any:
                    pair = TunnelPair()
                    app = imports_app(store, host_registry=pair.registry, host=host_record())
                    cut: list[bool] = []
                    loads: list[str] = []
                    host_cut = threading.Event()

                    def hold_after_first_load(session_id: str) -> None:
                        # Later reads wait for the cut-off, so the host can't send every
                        # session and its done frame before a slow first import cuts it.
                        loads.append(session_id)
                        if len(loads) > 1:
                            host_cut.wait(timeout=10)

                    def on_append(_conversation_id: str, _items: list[Any]) -> None:
                        if not cut:
                            cut.append(True)
                            cut_off(pair)
                            host_cut.set()

                    store.on_append = on_append
                    with patch_local_sessions(
                        {sid: local_session(sid) for sid in ids},
                        load_delay_s=0.05,
                        before_load=hold_after_first_load,
                    ):
                        async with pair:
                            async with client(app) as http:
                                return await http.post("/v1/imports/local", json=_stream_body())

                response = asyncio.run(scenario())
                assert response.status_code == 500, response.text
                error = response.json()["error"]
                assert (error["code"], error["import_code"], error["retryable"]) == (
                    ErrorCode.INTERNAL_ERROR,
                    ImportErrorCode.HOST_DISCONNECTED,
                    True,
                )
                # What was saved before the drop stays saved, and the body counts it.
                saved = [
                    sid
                    for sid in ids
                    if store.find_conversation_by_external_session_id(sid) is not None
                ]
                assert 1 <= len(saved) == error["imported"] < 3

    # ── A silent registered tunnel fails fast ────────────────────────────────────

    def test_silent_tunnel_is_unreachable_before_any_wait(self) -> None:
        async def scenario() -> None:
            pair = TunnelPair()
            pair.conn.last_frame_monotonic = time.monotonic() - 200  # dead for > 1.5 x 60 s
            app = imports_app(
                self.new_store(),
                host_registry=pair.registry,
                host=host_record(),
                ping_interval_s=60.0,
            )
            # Pings go out at most half the liveness window apart, so 60 s needs 120 s.
            app.state.host_liveness_ttl_s = lambda: 120.0
            events = await _stream(app)
            error = _error_event(events)
            assert error["code"] == ImportErrorCode.HOST_UNREACHABLE
            assert "isn't responding" in error["message"]
            assert pair.conn.outbound_queue.empty()  # no import request was sent

        asyncio.run(scenario())

    def test_recently_heard_tunnel_is_not_flagged(self) -> None:
        async def scenario() -> None:
            pair = TunnelPair()
            pair.conn.last_frame_monotonic = time.monotonic() - 70  # within 1.5 x 60 s
            # A wall clock set forward since the last frame is not silence.
            pair.conn.last_frame_at = time.time() - 10_000
            app = imports_app(
                self.new_store(),
                host_registry=pair.registry,
                host=host_record(),
                ping_interval_s=60.0,
            )
            # Pings go out at most half the liveness window apart, so 60 s needs 120 s.
            app.state.host_liveness_ttl_s = lambda: 120.0
            with patch_local_sessions({"s0": local_session("s0")}):
                async with pair:
                    events = await _stream(app)
            assert events[-1] == {**events[-1], "event": "done", "imported": 1, "failed": 0}

        asyncio.run(scenario())

    def test_a_cadence_cut_applies_once_the_tunnel_pings_at_it(self) -> None:
        # The hook is cut from 60 s to 30 s while the tunnel sleeps out a 60 s ping.
        # The import judges the host by the pings it is actually sent: within 1.5 x
        # 60 s it is reached, as while the pong to the last 60 s-paced ping is on its
        # way. Once 30 s pings have gone out unanswered, 50 s of silence is a dead host.
        for name, ticks_s, silent_s, reached in (
            ("60s-sleep-in-flight", [60.0], 50, True),
            ("first-30s-sleep", [60.0, 30.0], 85, True),
            ("30s-pings-unanswered", [60.0, 30.0, 30.0], 50, False),
        ):
            with self.subTest(name):
                asyncio.run(self._cadence_cut_scenario(name, ticks_s, silent_s, reached=reached))

    async def _cadence_cut_scenario(
        self, session_id: str, ticks_s: list[float], silent_s: int, *, reached: bool
    ) -> None:
        from omnigent.server.routes.host_tunnel import _PingSilenceWindow

        # The gap the ping loop publishes after these ticks.
        window = _PingSilenceWindow(60.0)
        for tick_s in ticks_s:
            window.next_tick(tick_s)
        pair = TunnelPair()
        pair.conn.ping_gap_s = window.gap_s
        pair.conn.last_frame_monotonic = time.monotonic() - silent_s
        app = imports_app(
            self.new_store(),
            host_registry=pair.registry,
            host=host_record(),
            ping_interval_s=30.0,
        )
        if not reached:
            error = _error_event(await _stream(app))
            assert error["code"] == ImportErrorCode.HOST_UNREACHABLE
            assert pair.conn.outbound_queue.empty()  # no import request was sent
            return
        # Each case its own session: the cases share this test's database.
        with patch_local_sessions({session_id: local_session(session_id)}):
            async with pair:
                events = await _stream(app)
        assert events[-1] == {**events[-1], "event": "done", "imported": 1, "failed": 0}

    # ── Stall detection ──────────────────────────────────────────────────────────

    def test_legacy_host_stall_keeps_the_original_timeout(self) -> None:
        self.setattr(imports_module, "_HOST_IMPORT_TIMEOUT_S", 0.3)

        async def scenario() -> None:
            store = self.new_store()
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

    def test_classified_errors_keep_the_global_code(self) -> None:
        error = LocalImportError(
            "x",
            import_code=ImportErrorCode.HOST_DISCONNECTED,
            code=ErrorCode.INTERNAL_ERROR,
            http_status=503,
        )
        assert isinstance(error, OmnigentError)
        assert error.http_status == 503
        assert error.fields == {"import_code": "host_disconnected", "retryable": True}
        with mock.patch.object(imports_module, "_logger"):
            report = imports_module._record_local_import_failure(error)
        assert (report.import_code, report.message, report.retryable) == (
            "host_disconnected",
            "x",
            True,
        )


if __name__ == "__main__":
    unittest.main()
