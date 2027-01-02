"""Concurrent saves in a host-mediated local import: how many saves overlap, the memory
bound that keeps large sessions apart, and the tally when saves overlap.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi import FastAPI

from omnigent.host import frames as frames_module
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.feature_flags import Feature
from omnigent.server.routes import imports as imports_module
from omnigent.server.routes.host_tunnel import LazyImportSessionPayload
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from tests._helpers.import_host_harness import (
    HOST_ID,
    ImportPatchTestCase,
    ImportStores,
    TunnelPair,
    client,
    host_record,
    imports_app,
    local_session,
    ndjson,
    patch_local_sessions,
    serving_features,
)

_MiB = 1024 * 1024


class _SaveOverlap:
    """Counts how many appends are running at once, across the executor's threads."""

    def __init__(self, hold_s: float) -> None:
        self._hold_s = hold_s
        self._lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def __call__(self, _conversation_id: str, _items: list[Any]) -> None:
        with self._lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(self._hold_s)
        with self._lock:
            self.active -= 1


def _body() -> dict[str, Any]:
    return {"host_id": HOST_ID, "source": "all", "limit": 10}


async def _stream(app: Any) -> list[dict[str, Any]]:
    async with client(app) as http:
        response = await http.post("/v1/imports/local/stream", json=_body())
    assert response.status_code == 200, response.text
    return ndjson(response)


class ConcurrentSavesTest(ImportPatchTestCase):
    def _run(
        self,
        *,
        features: set[Feature],
        concurrency: Any | None,
        sessions: int = 4,
    ) -> tuple[_SaveOverlap, list[dict[str, Any]]]:
        overlap = _SaveOverlap(hold_s=0.08)

        async def scenario() -> list[dict[str, Any]]:
            # A run of its own database, so an earlier run's sessions are not already there.
            stores = ImportStores()
            self.addCleanup(stores.close)
            store = stores.conversation_store()
            store.on_append = overlap
            pair = TunnelPair()
            app = imports_app(store, host_registry=pair.registry, host=host_record())
            if concurrency is not None:
                app.state.import_save_concurrency = concurrency
            fixtures = {f"s{i}": local_session(f"s{i}") for i in range(sessions)}
            with serving_features(features), patch_local_sessions(fixtures):
                async with pair:
                    return await _stream(app)

        return overlap, asyncio.run(scenario())

    def test_saves_overlap_only_while_the_gate_is_on(self) -> None:
        off, events = self._run(features=set(), concurrency=lambda: 4)
        assert off.peak == 1
        assert events[-1]["imported"] == 4

        on, events = self._run(features={Feature.IMPORT_CONCURRENT_SAVES}, concurrency=lambda: 4)
        assert on.peak >= 2
        assert events[-1]["imported"] == 4

    def test_with_the_gate_on_and_no_deployment_value_saves_are_serial(self) -> None:
        overlap, events = self._run(features={Feature.IMPORT_CONCURRENT_SAVES}, concurrency=None)
        assert overlap.peak == 1
        assert events[-1]["imported"] == 4

    def test_a_broken_override_falls_back_to_one_save_at_a_time(self) -> None:
        def broken() -> int:
            raise RuntimeError("no value")

        overlap, events = self._run(features={Feature.IMPORT_CONCURRENT_SAVES}, concurrency=broken)
        assert overlap.peak == 1
        assert events[-1]["event"] == "done" and events[-1]["imported"] == 4

    def test_overlapping_saves_keep_each_session_once_and_the_tally_right(self) -> None:
        self.setattr(
            imports_module,
            "_LOCAL_IMPORT_IN_FLIGHT_EXTRA_COST",
            64 * _MiB,
        )

        async def scenario() -> list[dict[str, Any]]:
            store = self.new_store()
            # One session is already stored, so the import counts it as already imported.
            existing = store.create_conversation()
            store.set_external_session_id(existing.id, "s0")
            pair = TunnelPair()
            app = imports_app(store, host_registry=pair.registry, host=host_record())
            app.state.import_save_concurrency = lambda: 3
            fixtures = {f"s{i}": local_session(f"s{i}") for i in range(5)}
            fixtures["s2"] = ValueError("unreadable on the host")
            with (
                serving_features({Feature.IMPORT_CONCURRENT_SAVES}),
                patch_local_sessions(fixtures),
            ):
                async with pair:
                    events = await _stream(app)
            assert sorted(store.external) == ["s0", "s1", "s3", "s4"]
            return events

        events = asyncio.run(scenario())
        done = events[-1]
        assert done["event"] == "done" and done["complete"] is True
        assert (done["imported"], done["already_imported"], done["failed"]) == (3, 1, 1)
        (failure,) = done["failures"]
        assert failure["external_session_id"] == "s2"
        session_lines = [event for event in events if event["event"] == "session"]
        assert len(session_lines) == 3
        assert len({event["session_id"] for event in session_lines}) == 3


class SaveMemoryBoundTest(ImportPatchTestCase):
    def test_a_save_starts_beside_others_only_within_the_in_flight_bound(self) -> None:
        limit = imports_module._LOCAL_IMPORT_IN_FLIGHT_EXTRA_COST
        assert imports_module._admits_save([], 10 * limit) is True
        # Two large saves never run together: the smaller of the pair is the extra.
        assert imports_module._admits_save([limit - 4 * _MiB], limit - 4 * _MiB) is True
        assert imports_module._admits_save([limit, limit], limit) is False
        # An undecoded (chunked) session counts as the most expensive.
        assert imports_module._admits_save([limit, 1], None) is False
        assert imports_module._admits_save([4 * _MiB], None) is True

    def test_save_cost_is_sized_by_the_received_length_and_the_item_count(self) -> None:
        assert imports_module._session_save_cost({"items": "no", "serialized_chars": 9}) == 0
        session = {"items": [{"a": 1}, {"b": 2}], "serialized_chars": 500}
        assert imports_module._session_save_cost(session) == 2 * 500 + 2 * 1700

    def test_a_large_single_item_is_costed_without_encoding_it_again(self) -> None:
        """One item can hold most of a 512 MiB session, and the C encoder holds the GIL for it."""
        big_item = {"type": "message", "data": {"content": "x" * (8 * _MiB)}}
        received = 8 * _MiB + 200  # the host's frame, envelope included
        session = {"items": [big_item], "serialized_chars": received}
        with mock.patch.object(
            imports_module.json, "dumps", side_effect=AssertionError("items re-encoded")
        ):
            cost = imports_module._session_save_cost(session)
        assert cost == 2 * received + 1700


class LiveOffAdmissionTest(ImportPatchTestCase):
    def test_a_session_decoded_after_the_gate_turns_off_waits_for_the_save_beside_it(
        self,
    ) -> None:
        # Sessions this small are streamed in chunks, so they arrive as lazy payloads.
        self.setattr(frames_module, "IMPORT_SESSION_CHUNK_CHARS", 64)
        first_saving = threading.Event()
        second_decoded = threading.Event()
        second_saving = threading.Event()
        release_first = threading.Event()
        log: list[tuple[str, str]] = []
        lock = threading.Lock()
        flags: set[Feature] = {Feature.IMPORT_CONCURRENT_SAVES}
        takes = [0]

        def on_append(_conversation_id: str, items: list[Any]) -> None:
            label = items[0].data.content[0]["text"].split()[0]
            with lock:
                log.append(("start", label))
            if label == "first":
                first_saving.set()
                release_first.wait(timeout=10)  # bounded, so a failing run cannot hang
            if label == "second":
                second_saving.set()
            with lock:
                log.append(("end", label))

        original_take = LazyImportSessionPayload.take

        def take(payload: LazyImportSessionPayload) -> dict[str, Any]:
            takes[0] += 1
            if takes[0] == 1:
                return original_take(payload)
            # The second session is decoded while the first one is saving, and the live
            # gate turns off during that decode.
            first_saving.wait(timeout=10)
            flags.discard(Feature.IMPORT_CONCURRENT_SAVES)
            try:
                return original_take(payload)
            finally:
                second_decoded.set()

        async def scenario() -> tuple[list[dict[str, Any]], bool]:
            # A run of its own database, so an earlier run's sessions are not already there.
            stores = ImportStores()
            self.addCleanup(stores.close)
            store = stores.conversation_store()
            store.on_append = on_append
            pair = TunnelPair()
            app = imports_app(store, host_registry=pair.registry, host=host_record())
            app.state.import_save_concurrency = lambda: 4
            # The host reads the oldest session first, which is the last one listed here.
            sessions = {
                "s1": local_session("s1", text="second"),
                "s0": local_session("s0", text="first"),
            }
            with (
                serving_features(flags),
                mock.patch.object(LazyImportSessionPayload, "take", take),
                patch_local_sessions(sessions),
            ):
                async with pair:
                    async with client(app) as http:
                        request = asyncio.ensure_future(
                            http.post("/v1/imports/local/stream", json=_body())
                        )
                        assert await asyncio.to_thread(second_decoded.wait, 10)
                        # Bounded: the second save must not start while the first is held.
                        second_started = await asyncio.to_thread(second_saving.wait, 1.0)
                        release_first.set()
                        response = await request
            assert response.status_code == 200, response.text
            return ndjson(response), second_started

        events, second_started = asyncio.run(scenario())
        assert second_started is False
        assert log == [
            ("start", "first"),
            ("end", "first"),
            ("start", "second"),
            ("end", "second"),
        ]
        assert events[-1]["event"] == "done" and events[-1]["imported"] == 2


class LiveOffEstimateTest(ImportPatchTestCase):
    def test_once_the_gate_turns_off_mid_import_no_further_save_is_estimated(self) -> None:
        # The gate is on when the import starts, so its deployment concurrency is read as 4.
        flags: set[Feature] = {Feature.IMPORT_CONCURRENT_SAVES}
        real_cost = imports_module._session_save_cost
        estimates_before_off: list[int] = []
        estimates_after_off: list[int] = []

        def estimate(session: Any) -> int:
            if Feature.IMPORT_CONCURRENT_SAVES in flags:
                # The first estimate turns the gate off, so every later one is after live-off.
                estimates_before_off.append(1)
                flags.discard(Feature.IMPORT_CONCURRENT_SAVES)
            else:
                estimates_after_off.append(1)
            return real_cost(session)

        async def scenario() -> list[dict[str, Any]]:
            pair = TunnelPair()
            app = imports_app(self.new_store(), host_registry=pair.registry, host=host_record())
            app.state.import_save_concurrency = lambda: 4
            sessions = {f"s{i}": local_session(f"s{i}", text=f"t{i}") for i in range(3)}
            with (
                serving_features(flags),
                mock.patch.object(imports_module, "_session_save_cost", side_effect=estimate),
                patch_local_sessions(sessions),
            ):
                async with pair:
                    return await _stream(app)

        events = asyncio.run(scenario())
        assert events[-1]["event"] == "done" and events[-1]["imported"] == 3
        assert estimates_before_off
        assert estimates_after_off == []


class LazyPayloadTest(ImportPatchTestCase):
    def test_a_chunked_session_decodes_only_when_taken(self) -> None:
        text = json.dumps(
            {
                "external_session_id": "s0",
                "workspace": None,
                "items": [],
                "title": None,
                "source": "claude",
                "archived": False,
            }
        )
        payload = LazyImportSessionPayload(3, text, HOST_ID)
        assert payload["total"] == 3
        taken = payload.take()
        assert taken["external_session_id"] == "s0"
        # Handed over once: what is left reads as the placeholder.
        assert payload["total"] == 3 and "external_session_id" not in payload

    def test_a_taken_chunked_session_carries_the_length_it_arrived_with(self) -> None:
        text = json.dumps({"external_session_id": "s0", "items": [], "source": "claude"})
        taken = LazyImportSessionPayload(3, text, HOST_ID).take()
        assert taken["serialized_chars"] == len(text)

    def test_a_corrupt_chunked_session_reads_as_the_placeholder(self) -> None:
        payload = LazyImportSessionPayload(3, "{not json", HOST_ID)
        assert payload.take() == {"total": 3}


def test_create_app_hands_the_save_concurrency_to_the_import_route(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))

    def build(**extra: Any) -> FastAPI:
        return create_app(
            agent_store=SqlAlchemyAgentStore(db_uri),
            file_store=SqlAlchemyFileStore(db_uri),
            conversation_store=SqlAlchemyConversationStore(db_uri),
            artifact_store=artifact_store,
            agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
            **extra,
        )

    assert build(import_save_concurrency=3).state.import_save_concurrency == 3
    assert build().state.import_save_concurrency is None
