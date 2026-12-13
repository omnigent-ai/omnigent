"""Concurrent saves in the streamed local-session import route.

Saves overlap up to ``import_save_concurrency`` (default 1) within a memory bound.
The buffered route stays serial; the store is a slow double, the host scripted or real.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
import tracemalloc
from collections import defaultdict
from collections.abc import Coroutine
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast
from unittest import mock

from fastapi import FastAPI

from omnigent.host import frames as host_frames
from omnigent.host.frames import (
    HOST_CAPABILITIES,
    HostHelloFrame,
    HostImportLocalCancelFrame,
    HostImportLocalFrame,
    HostImportLocalSessionChunkFrame,
    decode_host_frame,
)
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes import imports as imports_module
from omnigent.server.routes.host_tunnel import LazyImportSessionPayload
from omnigent.session_import.errors import ImportErrorCode
from omnigent.session_import.models import SessionImportEmptyError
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


def _cid(external_session_id: str) -> str:
    return imports_module._import_conversation_id("claude", external_session_id)


def _raw_items(session_id: str, count: int = 1) -> list[dict[str, Any]]:
    return [
        {
            "type": "message",
            "response_id": f"r{i}",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": f"{session_id} {i}"}],
            },
        }
        for i in range(count)
    ]


def _session(session_id: str, *, total: int, items: int = 1) -> tuple[str, dict[str, Any]]:
    """One ``session`` queue entry, as the tunnel receive loop enqueues it."""
    return (
        "session",
        {
            "total": total,
            "external_session_id": session_id,
            "workspace": "/repo",
            "items": _raw_items(session_id, items),
            "title": None,
            "source": "claude",
        },
    )


def _chunked(session_id: str, *, total: int, items: int = 1) -> tuple[str, Any]:
    """A reassembled chunked session, queued undecoded as the tunnel does."""
    payload = dict(_session(session_id, total=total, items=items)[1])
    del payload["total"]
    return ("session", LazyImportSessionPayload(total, json.dumps(payload), HOST_ID))


def _cost(items: int) -> int:
    return imports_module._session_save_cost(_raw_items("s", items))


def _done(**fields: Any) -> tuple[str, dict[str, Any]]:
    return ("done", {"status": "ok", "failed": 0, "skipped": 0, "failures": [], **fields})


class SlowStore(FakeConversationStore):
    """Appends take ``delay`` seconds in their worker thread; tracks overlap."""

    def __init__(self, *, delay: float = 0.0, delays: dict[str, float] | None = None) -> None:
        super().__init__()
        self.delay = delay
        self.delays = {_cid(sid): value for sid, value in (delays or {}).items()}
        # A conversation id here blocks its append until the event is set.
        self.gates: dict[str, threading.Event] = {}
        self.started: defaultdict[str, threading.Event] = defaultdict(threading.Event)
        self.active = 0
        self.max_active = 0
        # Every set of conversations appending at once, as appends start.
        self.running: set[str] = set()
        self.overlaps: list[frozenset[str]] = []
        self._lock = threading.Lock()

    def append(self, conversation_id: str, items: list[Any]) -> list[Any]:
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.running.add(conversation_id)
            self.overlaps.append(frozenset(self.running))
        try:
            self.started[conversation_id].set()
            gate = self.gates.get(conversation_id)
            if gate is not None:
                gate.wait(10)
            time.sleep(self.delays.get(conversation_id, self.delay))
            stored = super().append(conversation_id, items)
        finally:
            with self._lock:
                self.active -= 1
                self.running.discard(conversation_id)
        return stored


class ForgetfulStore(SlowStore):
    """Keeps no items, so traced memory is only what a save holds while it runs.

    Each append waits (up to 10 s) until ``hold`` appends run at once, so a run
    that admits that many saves reliably holds them all together.
    """

    def __init__(self, *, hold: int) -> None:
        super().__init__(delay=0.3)
        self.hold = hold
        self._arrived = threading.Condition()
        self._count = 0

    def append(self, conversation_id: str, items: list[Any]) -> list[Any]:
        with self._arrived:
            self._count += 1
            self._arrived.notify_all()
            self._arrived.wait_for(lambda: self._count >= self.hold, timeout=10)
        super().append(conversation_id, items[:1])
        return []


class ScriptedHost:
    """A registered tunnel whose frames the test enqueues directly."""

    def __init__(self) -> None:
        self.registry = HostRegistry()
        self.conn = self.registry.register(
            HOST_ID,
            ws=cast(Any, None),
            hello=HostHelloFrame(
                version="0",
                frame_protocol_version=1,
                name="laptop",
                capabilities=list(HOST_CAPABILITIES),
            ),
            owner=None,
            workspace_id=0,
        )
        self.sent: list[Any] = []

    async def serve(self, script: list[tuple[str, Any]]) -> None:
        """Answer the import request with ``script`` (``("sleep", s)`` pauses)."""
        frame = await self.conn.outbound_queue.get()
        request = decode_host_frame(frame.data if frame is not None else "")
        assert isinstance(request, HostImportLocalFrame)
        self.sent.append(request)
        queue = self.conn.pending_import_local[request.request_id]
        for kind, data in script:
            if kind == "sleep":
                await asyncio.sleep(data)
                continue
            queue.put_nowait((kind, data))

    def cancel_frames(self) -> list[HostImportLocalCancelFrame]:
        while not self.conn.outbound_queue.empty():
            frame = self.conn.outbound_queue.get_nowait()
            if frame is not None:
                self.sent.append(decode_host_frame(frame.data))
        return [frame for frame in self.sent if isinstance(frame, HostImportLocalCancelFrame)]


def _run(coro: Coroutine[Any, Any, Any]) -> Any:
    """Run ``coro`` with a worker pool wide enough that only the import's cap binds."""

    async def main() -> Any:
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=64))
        return await coro

    return asyncio.run(main())


def _app(
    store: FakeConversationStore, host: ScriptedHost | TunnelPair, concurrency: Any = None
) -> FastAPI:
    app = imports_app(store, host_registry=host.registry, host=host_record())
    if concurrency is not None:
        app.state.import_save_concurrency = (
            concurrency if callable(concurrency) else (lambda: concurrency)
        )
    return app


async def _post(app: FastAPI, route: str = "/v1/imports/local/stream", **body: Any) -> Any:
    async with client(app) as http:
        return await http.post(
            route, json={"host_id": HOST_ID, "source": "all", "limit": 50, **body}
        )


async def _stream(
    app: FastAPI, host: ScriptedHost, script: list[tuple[str, Any]]
) -> list[dict[str, Any]]:
    feeder = asyncio.create_task(host.serve(script))
    try:
        response = await _post(app)
    finally:
        feeder.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await feeder
    assert response.status_code == 200, response.text
    return ndjson(response)


def _kinds(events: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [event for event in events if event["event"] == kind]


async def _until(predicate: Any, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.02)


class ImportConcurrencyTest(ImportPatchTestCase):
    def setUp(self) -> None:
        super().setUp()
        # Overlap is the gated path; the off path has its own test below.
        self.setattr(imports_module, "import_concurrent_saves_enabled", lambda: True)
        # Remembered ids are probed only while their gate is on.
        self.setattr(imports_module, "import_skip_known_enabled", lambda: True)

    def test_default_is_serial_and_capped_at_thirty_two(self) -> None:
        assert imports_module.LOCAL_IMPORT_CONCURRENCY == 1
        assert imports_module._LOCAL_IMPORT_MAX_CONCURRENCY == 32
        # A stream deadline is opt-in, since the proxy budget depends on the deployment.
        assert imports_module._LOCAL_IMPORT_STREAM_DEADLINE_S is None

    def test_default_budget_keeps_typical_sessions_four_at_a_time(self) -> None:
        # A large real session: ~1,600 items, ~2 MiB.
        typical = _cost(1600) + imports_module._IMPORT_SAVE_COST_PER_BYTE * 2 * 1024 * 1024
        assert imports_module._admits_save([typical] * 3, typical)
        # A 100,000-item session never saves beside another one.
        huge = _cost(100_000)
        assert not imports_module._admits_save([huge], huge)
        assert imports_module._admits_save([huge, typical, typical], typical)
        # Undecoded (chunked) sessions count as the most expensive.
        assert imports_module._admits_save([typical], None)
        assert not imports_module._admits_save([huge], None)
        assert imports_module._admits_save([], None)

    # ── overlap and the two caps ─────────────────────────────────────────────

    def test_concurrency_stays_serial_while_the_gate_is_off(self) -> None:
        # The deployment asks for eight, but the gate is off: one save at a time. If the
        # gate is removed, the saves overlap and this fails.
        gate = mock.Mock(return_value=False)
        self.setattr(imports_module, "import_concurrent_saves_enabled", gate)

        async def scenario() -> None:
            store = SlowStore(delay=0.05)
            host = ScriptedHost()
            events = await _stream(
                _app(store, host, 8),
                host,
                [_session(f"s{i}", total=6) for i in range(6)] + [_done()],
            )
            assert events[-1]["imported"] == 6
            assert store.max_active == 1

        _run(scenario())
        assert gate.call_count >= 1

    def test_turning_the_gate_off_mid_import_admits_no_new_overlap(self) -> None:
        # Four saves are running when the gate turns off. They finish; each session
        # after them saves alone.
        state = {"on": True}
        self.setattr(imports_module, "import_concurrent_saves_enabled", lambda: state["on"])

        async def scenario() -> None:
            store = SlowStore()
            held = [threading.Event() for _ in range(4)]
            for number, gate in enumerate(held):
                store.gates[_cid(f"s{number}")] = gate
            host = ScriptedHost()
            app = _app(store, host, 4)
            feeder = asyncio.create_task(
                host.serve([_session(f"s{i}", total=8) for i in range(8)] + [_done()])
            )
            try:
                posted = asyncio.ensure_future(_post(app))
                await _until(
                    lambda: all(store.started[_cid(f"s{number}")].is_set() for number in range(4))
                )
                state["on"] = False
                held[0].set()  # one of the four finishes; three are still saving
                await asyncio.sleep(0.3)
                assert len(store.overlaps) == 4
                for gate in held[1:]:
                    gate.set()
                response = await posted
            finally:
                feeder.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await feeder
            assert response.status_code == 200, response.text
            events = ndjson(response)
            assert (events[-1]["imported"], events[-1]["complete"]) == (8, True)
            assert store.max_active == 4
            assert [len(running) for running in store.overlaps[4:]] == [1, 1, 1, 1]

        _run(scenario())

    def test_saves_overlap_up_to_the_concurrency(self) -> None:
        async def scenario() -> None:
            store = SlowStore(delay=0.25)
            host = ScriptedHost()
            app = _app(store, host, 8)
            script = [_session(f"s{i}", total=16) for i in range(16)] + [_done()]
            started = time.monotonic()
            events = await _stream(app, host, script)
            elapsed = time.monotonic() - started
            done = events[-1]
            assert (done["imported"], done["failed"], done["complete"]) == (16, 0, True)
            assert store.max_active == 8
            # Serial would be 16 x 0.25 = 4 s; two waves of eight is ~0.5 s.
            assert elapsed < 1.6, elapsed
            assert sorted(store.external) == sorted(f"s{i}" for i in range(16))

        _run(scenario())

    def test_count_cap_bounds_saves_in_flight(self) -> None:
        async def scenario() -> None:
            store = SlowStore(delay=0.15)
            host = ScriptedHost()
            events = await _stream(
                _app(store, host, 3),
                host,
                [_session(f"s{i}", total=9) for i in range(9)] + [_done()],
            )
            assert events[-1]["imported"] == 9
            assert store.max_active == 3

        _run(scenario())

    def test_two_large_sessions_never_save_at_once_while_small_ones_overlap(self) -> None:
        # Room for three one-item saves beside the most expensive one.
        self.setattr(imports_module, "_LOCAL_IMPORT_IN_FLIGHT_EXTRA_COST", 3 * _cost(1))
        large = {_cid("big1"), _cid("big2"), _cid("big3")}

        async def scenario(concurrency: int) -> SlowStore:
            store = SlowStore(delay=0.15)
            host = ScriptedHost()
            script = [
                *(_session(f"a{i}", total=11) for i in range(3)),
                _session("big1", total=11, items=400),
                _chunked("big2", total=11, items=400),
                *(_session(f"b{i}", total=11) for i in range(3)),
                _session("big3", total=11, items=400),
                *(_session(f"c{i}", total=11) for i in range(2)),
                _done(),
            ]
            events = await _stream(_app(store, host, concurrency), host, script)
            assert (events[-1]["imported"], events[-1]["failed"]) == (11, 0)
            assert len(store.items[_cid("big2")]) == 400
            return store

        store = cast(SlowStore, _run(scenario(4)))
        assert max(len(running & large) for running in store.overlaps) == 1
        # Small sessions still overlap, also beside a large one.
        assert max(len(running - large) for running in store.overlaps) >= 3
        assert any(len(running & large) == 1 and len(running) > 1 for running in store.overlaps)

    def test_concurrent_peak_memory_stays_near_the_serial_peak(self) -> None:
        # Four sessions each over the budget: the serial build holds one at a
        # time, and so must the concurrent one. The unbounded run shows the
        # measurement would catch four at once.
        items = 6000

        def peak(concurrency: int, extra_cost: int) -> int:
            self.setattr(imports_module, "_LOCAL_IMPORT_IN_FLIGHT_EXTRA_COST", extra_cost)

            async def scenario() -> int:
                store = ForgetfulStore(hold=4 if extra_cost > 4 * _cost(items) else 1)
                host = ScriptedHost()
                app = _app(store, host, concurrency)
                script = [_chunked(f"big{i}", total=4, items=items) for i in range(4)] + [_done()]
                tracemalloc.start()
                try:
                    start, _peak = tracemalloc.get_traced_memory()
                    events = await _stream(app, host, script)
                    _current, traced_peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                assert events[-1]["imported"] == 4
                assert store.max_active == (4 if extra_cost > 4 * _cost(items) else 1), (
                    store.max_active
                )
                return traced_peak - start

            return cast(int, _run(scenario()))

        peak(1, _cost(1))  # warm-up: one-time allocations (validators, clients) would count once
        serial = peak(1, _cost(1))
        bounded = peak(4, _cost(1))
        unbounded = peak(4, 100 * _cost(items))
        assert bounded < 1.2 * serial, (bounded, serial)
        assert unbounded > 3 * serial, (unbounded, serial)

    # ── lazy decode of chunked sessions ──────────────────────────────────────

    def test_chunked_sessions_wait_undecoded_until_their_save_starts(self) -> None:
        self.setattr(host_frames, "IMPORT_SESSION_CHUNK_CHARS", 4096)

        async def scenario() -> None:
            store = SlowStore(delay=0.0)
            gate = threading.Event()
            store.gates[_cid("first")] = gate
            pair = TunnelPair()
            app = _app(store, pair, 1)
            # The host sends the newest (last) first.
            sessions: dict[str, Any] = {
                "big1": local_session("big1", items=60, text="x" * 200),
                "big2": local_session("big2", items=60, text="y" * 200),
                "first": local_session("first"),
            }
            with patch_local_sessions(sessions):
                async with pair:
                    request = asyncio.create_task(_post(app))
                    await asyncio.to_thread(store.started[_cid("first")].wait, 5)
                    (queue,) = pair.conn.pending_import_local.values()

                    def queued() -> list[Any]:
                        # Nothing awaits in between, so the queue is put back as it was.
                        entries = [queue.get_nowait() for _ in range(queue.qsize())]
                        for entry in entries:
                            queue.put_nowait(entry)
                        return [data for kind, data in entries if kind == "session"]

                    await _until(lambda: len(queued()) == 2)
                    assert all(
                        isinstance(s, LazyImportSessionPayload) and not s.decoded for s in queued()
                    )
                    gate.set()
                    response = await request
            done = ndjson(response)[-1]
            assert (done["imported"], done["failed"], done["total"]) == (3, 0, 3)
            assert [len(store.items[_cid(sid)]) for sid in ("big1", "big2")] == [60, 60]
            assert (
                cast(Any, store.items[_cid("big2")][0].data).content[0]["text"] == "y" * 200 + " 0"
            )

        _run(scenario())

    def test_undecodable_chunked_session_counts_as_one_failure(self) -> None:
        for concurrency in (1, 4):
            with self.subTest(concurrency=concurrency):

                async def scenario(concurrency: int) -> None:
                    store = SlowStore(delay=0.05)
                    host = ScriptedHost()
                    not_a_session = json.dumps(
                        {"external_session_id": "bad-items", "items": "nope"}
                    )
                    script = [
                        _chunked("ok1", total=4, items=3),
                        (
                            "session",
                            LazyImportSessionPayload(4, '{"external_session_id": "cut', HOST_ID),
                        ),
                        ("session", LazyImportSessionPayload(4, not_a_session, HOST_ID)),
                        _session("ok2", total=4),
                        _done(),
                    ]
                    with self.assertLogs("omnigent.server.routes.host_tunnel", "WARNING") as logs:
                        events = await _stream(_app(store, host, concurrency), host, script)
                    done = events[-1]
                    assert (done["imported"], done["failed"], done["total"]) == (2, 2, 4)
                    assert len(logs.records) == 2
                    assert sorted(store.external) == ["ok1", "ok2"]

                _run(scenario(concurrency))

    # ── tallies ──────────────────────────────────────────────────────────────

    def test_mixed_outcomes_keep_exact_counts_at_any_concurrency(self) -> None:
        def run_once(concurrency: int) -> dict[str, Any]:
            async def scenario() -> dict[str, Any]:
                store = SlowStore(delay=0.05, delays={"ok1": 0.3})
                # Already imported by an earlier run.
                store.create_conversation(conversation_id=_cid("dup"), title="dup")
                store.set_external_session_id(_cid("dup"), "dup")

                def on_append(conversation_id: str, _items: list[Any]) -> None:
                    if conversation_id == _cid("broken-store"):
                        raise RuntimeError("store down")

                store.on_append = on_append
                host = ScriptedHost()
                no_items = _session("no-items", total=9)
                no_items[1]["items"] = None
                script = [
                    _session("ok1", total=9),
                    ("progress", {"done": 1, "total": 9, "skipped": 1}),  # host skipped one unread
                    _session("dup", total=9),
                    no_items,
                    ("session", {"total": 0}),  # a chunked session that never completed
                    _session("broken-store", total=9),
                    _session("ok2", total=9),
                    _done(
                        failed=2,
                        failures=[
                            {
                                "external_session_id": "empty",
                                "source": "claude",
                                "reason": "has no importable history",
                                "code": ImportErrorCode.SESSION_EMPTY,
                            },
                            {
                                "external_session_id": "unreadable",
                                "source": "claude",
                                "reason": "bad bytes",
                            },
                        ],
                    ),
                ]
                events = await _stream(_app(store, host, concurrency), host, script)
                done = events[-1]
                assert done["event"] == "done" and done["complete"] is True
                assert len(done["failures"]) == done["failed"] == len(_kinds(events, "failed"))
                assert (
                    len(done["skipped_sessions"])
                    == done["skipped"]
                    == len(_kinds(events, "skipped"))
                )
                assert len(_kinds(events, "session")) == done["imported"]
                return {
                    "counts": (
                        done["imported"],
                        done["already_imported"],
                        done["failed"],
                        done["skipped"],
                    ),
                    "total": done["total"],
                    "failed": sorted(str(f["external_session_id"]) for f in done["failures"]),
                    "codes": sorted(f["code"] for f in done["failures"]),
                    "stored": sorted(store.external),
                    "last_progress": _kinds(events, "progress")[-1]["done"],
                }

            return cast(dict[str, Any], _run(scenario()))

        serial = run_once(1)
        assert serial["counts"] == (2, 2, 4, 1)
        assert serial["total"] == 9
        assert serial["failed"] == ["None", "broken-store", "no-items", "unreadable"]
        assert serial["stored"] == ["dup", "ok1", "ok2"]
        # Every session frame processed plus the host's unread skip; the host's
        # own failures fold in at done.
        assert serial["last_progress"] == 7
        assert run_once(4) == serial

    def test_real_tunnel_with_chunked_empty_and_unreadable_sessions(self) -> None:
        self.setattr(host_frames, "IMPORT_SESSION_CHUNK_CHARS", 4096)

        async def scenario() -> None:
            store = SlowStore(delay=0.1)
            pair = TunnelPair()
            app = _app(store, pair, 4)
            sessions: dict[str, Any] = {
                "big": local_session("big", items=60, text="x" * 200),
                "a": local_session("a"),
                "empty": SessionImportEmptyError(
                    "Claude Code session 'empty' has no importable history"
                ),
                "b": local_session("b", items=3),
                "unreadable": ValueError("bad bytes"),
                "c": local_session("c"),
            }
            with patch_local_sessions(sessions):
                async with pair:
                    response = await _post(app)
            events = ndjson(response)
            done = events[-1]
            assert (
                done["imported"],
                done["already_imported"],
                done["failed"],
                done["skipped"],
            ) == (4, 0, 1, 1)
            assert done["total"] == 6 and done["complete"] is True
            assert [s["external_session_id"] for s in done["skipped_sessions"]] == ["empty"]
            assert [f["external_session_id"] for f in done["failures"]] == ["unreadable"]
            assert any(isinstance(f, HostImportLocalSessionChunkFrame) for f in pair.host_frames())
            assert len(store.items[_cid("big")]) == 60
            assert store.max_active > 1

        _run(scenario())

    def test_refs_come_out_as_saves_finish(self) -> None:
        async def scenario() -> None:
            store = SlowStore(delay=0.02, delays={"slow": 0.6})
            host = ScriptedHost()
            script = [_session(sid, total=3) for sid in ("slow", "fast1", "fast2")] + [_done()]
            events = await _stream(_app(store, host, 4), host, script)
            order = [event["session_id"] for event in _kinds(events, "session")]
            assert order[-1] == _cid("slow")
            assert set(order) == {_cid("slow"), _cid("fast1"), _cid("fast2")}
            # Progress only counts up (two saves finishing together share one).
            progress = [event["done"] for event in _kinds(events, "progress")]
            assert progress == sorted(set(progress)) and progress[-1] == 3
            assert events[-1]["imported"] == 3

        _run(scenario())

    # ── early ends ───────────────────────────────────────────────────────────

    def test_deadline_rolls_back_saves_still_running_after_the_grace(self) -> None:
        self.setattr(imports_module, "_LOCAL_IMPORT_STREAM_DEADLINE_S", 0.3)
        self.setattr(imports_module, "_LOCAL_IMPORT_DRAIN_GRACE_S", 0.3)

        async def scenario() -> None:
            store = SlowStore(delay=0.01)
            gate = threading.Event()
            store.gates[_cid("stuck")] = gate
            host = ScriptedHost()
            # No done frame: the host is still reading when the budget runs out.
            script = [_session("quick", total=5), _session("stuck", total=5)]
            started = time.monotonic()
            events = await _stream(_app(store, host, 4), host, script)
            elapsed = time.monotonic() - started
            # Ends at deadline + grace, not when the stuck save finishes.
            assert elapsed < 1.5, elapsed
            (error,) = _kinds(events, "error")
            assert error["code"] == ImportErrorCode.TIME_LIMIT_REACHED
            done = events[-1]
            assert (done["imported"], done["failed"], done["complete"]) == (1, 0, False)
            assert [event["session_id"] for event in _kinds(events, "session")] == [_cid("quick")]
            # Only the saved session is skipped on the re-run.
            assert imports_module._continue_skip_ids(None, HOST_ID) == ["quick"]
            assert host.cancel_frames()
            gate.set()
            # The cut save finishes its writes, then is rolled back: no partial.
            await _until(lambda: _cid("stuck") in store.deleted)
            assert _cid("stuck") not in store.conversations
            assert "stuck" not in store.external
            assert "quick" in store.external

        _run(scenario())

    def test_host_disconnect_waits_for_running_saves_and_remembers_only_saved(self) -> None:
        async def scenario() -> None:
            store = SlowStore(delay=0.3)

            def on_append(conversation_id: str, _items: list[Any]) -> None:
                if conversation_id == _cid("broken"):
                    raise RuntimeError("store down")

            store.on_append = on_append
            host = ScriptedHost()
            script = [_session(sid, total=10) for sid in ("s0", "s1", "broken", "s2")]
            script.append(("disconnected", {}))
            events = await _stream(_app(store, host, 4), host, script)
            (error,) = _kinds(events, "error")
            assert error["code"] == ImportErrorCode.HOST_DISCONNECTED
            # Every save already running finished before the error.
            kinds = [event["event"] for event in events]
            assert kinds.index("error") > max(
                i for i, kind in enumerate(kinds) if kind == "session"
            )
            done = events[-1]
            assert (done["imported"], done["failed"]) == (3, 1)
            assert "disconnected after 4 of 10 sessions" in error["message"]
            assert (error["processed"], error["imported"], error["total"]) == (4, 3, 10)
            assert sorted(store.external) == ["s0", "s1", "s2"]
            assert sorted(imports_module._continue_skip_ids(None, HOST_ID)) == ["s0", "s1", "s2"]

        _run(scenario())

    def test_a_session_deleted_after_an_interrupted_batch_is_read_again(self) -> None:
        # The remembered ids are a hint: a session deleted before the re-run must
        # be sent to the host again instead of skipped as already imported.
        async def scenario() -> None:
            store = SlowStore()
            first = ScriptedHost()
            await _stream(
                _app(store, first, 4),
                first,
                [_session("s0", total=2), ("disconnected", {})],
            )
            assert imports_module._continue_skip_ids(None, HOST_ID) == ["s0"]
            await store.delete_conversation(_cid("s0"))

            second = ScriptedHost()
            events = await _stream(
                _app(store, second, 4), second, [_session("s0", total=1), _done()]
            )
            assert second.sent[0].skip_external_session_ids == []
            assert _kinds(events, "done")[0]["imported"] == 1
            assert store.find_conversation_by_external_session_id("s0") is not None

        _run(scenario())

    def test_client_gone_rolls_back_saves_in_flight_and_stops_the_host(self) -> None:
        async def scenario() -> None:
            store = SlowStore(delay=0.01)
            gate = threading.Event()
            store.gates[_cid("held")] = gate
            host = ScriptedHost()
            app = _app(store, host, 4)
            feeder = asyncio.create_task(
                host.serve([_session("done-first", total=5), _session("held", total=5)])
            )
            request = asyncio.create_task(_post(app))
            await asyncio.to_thread(store.started[_cid("held")].wait, 5)
            await _until(lambda: "done-first" in store.external)
            request.cancel()  # the client went away mid-stream
            with contextlib.suppress(asyncio.CancelledError):
                await request
            await feeder
            await _until(lambda: bool(host.cancel_frames()))
            gate.set()
            await _until(lambda: _cid("held") in store.deleted)
            assert _cid("held") not in store.conversations
            assert "held" not in store.external
            # A session committed before the disconnect stays (a re-run skips it).
            assert "done-first" in store.external

        _run(scenario())

    # ── the override and the serial paths ────────────────────────────────────

    def test_override_of_one_keeps_the_serial_event_order(self) -> None:
        async def scenario() -> None:
            store = SlowStore(delays={"s0": 0.2, "s1": 0.1, "s2": 0.0})
            host = ScriptedHost()
            script = [_session(f"s{i}", total=3) for i in range(3)] + [_done()]
            events = await _stream(_app(store, host, 1), host, script)
            assert store.max_active == 1
            assert [(e["event"], e.get("session_id") or e.get("done")) for e in events] == [
                ("session", _cid("s0")),
                ("progress", 1),
                ("session", _cid("s1")),
                ("progress", 2),
                ("session", _cid("s2")),
                ("progress", 3),
                ("done", None),
            ]

        _run(scenario())

    def test_override_is_read_per_request_clamped_and_fails_safe(self) -> None:
        self.setattr(imports_module, "LOCAL_IMPORT_CONCURRENCY", 2)
        self.setattr(imports_module, "_LOCAL_IMPORT_MAX_CONCURRENCY", 3)
        calls: list[int] = []

        def counted() -> int:
            calls.append(1)
            return 100

        def broken() -> int:
            raise RuntimeError("flag service down")

        cases: dict[str, tuple[Any, int]] = {
            "absent -> default": (None, 2),
            "raises -> default": (broken, 2),
            "zero -> serial": (lambda: 0, 1),
            "over the max -> max": (counted, 3),
        }
        for label, (override, expected) in cases.items():
            with self.subTest(case=label):

                async def scenario(override: Any, expected: int) -> None:
                    store = SlowStore(delay=0.15)
                    host = ScriptedHost()
                    events = await _stream(
                        _app(store, host, override),
                        host,
                        [_session(f"s{i}", total=6) for i in range(6)] + [_done()],
                    )
                    assert events[-1]["imported"] == 6
                    assert store.max_active == expected

                _run(scenario(override, expected))
        assert len(calls) == 1  # once per request, not per session

    def test_buffered_route_stays_serial_in_host_order(self) -> None:
        async def scenario() -> None:
            store = SlowStore(delays={"s0": 0.3, "s1": 0.2, "s2": 0.1, "s3": 0.0})
            host = ScriptedHost()
            app = _app(store, host, 8)
            feeder = asyncio.create_task(
                host.serve([_session(f"s{i}", total=4) for i in range(4)] + [_done()])
            )
            response = await _post(app, "/v1/imports/local")
            await feeder
            assert response.status_code == 200, response.text
            body = response.json()
            assert [ref["session_id"] for ref in body["sessions"]] == [
                _cid(f"s{i}") for i in range(4)
            ]
            assert (
                body["imported"],
                body["already_imported"],
                body["failed"],
                body["skipped"],
            ) == (4, 0, 0, 0)
            assert store.max_active == 1

        _run(scenario())
