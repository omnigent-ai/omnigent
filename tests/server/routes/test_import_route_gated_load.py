"""The gated load features of a host-mediated local import: progress lines, the time
limit, the host cancel, and the skip list a re-run sends. Each feature runs with its
gate off, which must match the behaviour before the gate existed, and with it on.
"""

from __future__ import annotations

import asyncio
import itertools
from types import SimpleNamespace
from typing import Any
from unittest import mock

from omnigent.errors import ErrorCode
from omnigent.host import connect as connect_module
from omnigent.host.frames import (
    HostImportLocalCancelFrame,
    HostImportLocalFrame,
    HostImportLocalProgressFrame,
    HostImportLocalProgressStopFrame,
    decode_host_frame,
)
from omnigent.server.feature_flags import Feature
from omnigent.server.routes import imports as imports_module
from omnigent.session_import.errors import ImportErrorCode, import_code_is_retryable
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
    serving_features,
)


def _stream_body(**overrides: Any) -> dict[str, Any]:
    return {"host_id": HOST_ID, "source": "all", "limit": 10, **overrides}


async def _stream(app: Any, **body: Any) -> list[dict[str, Any]]:
    async with client(app) as http:
        response = await http.post("/v1/imports/local/stream", json=_stream_body(**body))
    assert response.status_code == 200, response.text
    return ndjson(response)


def _requests(pair: TunnelPair) -> list[HostImportLocalFrame]:
    return [frame for frame in pair.to_host if isinstance(frame, HostImportLocalFrame)]


def _sessions(count: int) -> dict[str, Any]:
    return {f"s{i}": local_session(f"s{i}") for i in range(count)}


class ImportProgressLinesTest(ImportPatchTestCase):
    def test_progress_lines_report_the_host_count_while_the_flag_is_on(self) -> None:
        self.setattr(connect_module, "_IMPORT_PROGRESS_INTERVAL_S", 0.02)

        async def scenario() -> list[dict[str, Any]]:
            pair = TunnelPair()
            app = imports_app(self.new_store(), host_registry=pair.registry, host=host_record())
            with (
                serving_features({Feature.IMPORT_PROGRESS}),
                patch_local_sessions(_sessions(2), load_delay_s=0.15),
            ):
                async with pair:
                    return await _stream(app)

        events = asyncio.run(scenario())
        progress = [event for event in events if event["event"] == "progress"]
        assert progress and progress[0] == {"event": "progress", "done": 0, "total": None}
        assert {"event": "progress", "done": 2, "total": 2} in progress
        # Repeated counts are not sent twice in a row.
        pairs = [(event["done"], event["total"]) for event in progress]
        assert all(a != b for a, b in itertools.pairwise(pairs))
        assert events[-1]["event"] == "done" and events[-1]["imported"] == 2

    def test_progress_is_off_by_default_and_the_request_says_so(self) -> None:
        async def scenario() -> tuple[list[dict[str, Any]], TunnelPair]:
            pair = TunnelPair()
            app = imports_app(self.new_store(), host_registry=pair.registry, host=host_record())
            with serving_features(set()), patch_local_sessions(_sessions(2)):
                async with pair:
                    events = await _stream(app)
                    return events, pair

        events, pair = asyncio.run(scenario())
        assert [event for event in events if event["event"] == "progress"] == []
        (request,) = _requests(pair)
        assert request.progress is False and request.skip_external_session_ids == []
        assert not [f for f in pair.host_frames() if isinstance(f, HostImportLocalProgressFrame)]
        assert events[-1]["event"] == "done" and events[-1]["imported"] == 2

    def test_turning_progress_off_mid_import_sends_the_host_one_stop_frame(self) -> None:
        self.setattr(connect_module, "_IMPORT_PROGRESS_INTERVAL_S", 0.02)

        async def scenario() -> tuple[list[dict[str, Any]], TunnelPair]:
            store = self.new_store()
            pair = TunnelPair()
            app = imports_app(store, host_registry=pair.registry, host=host_record())
            with (
                serving_features({Feature.IMPORT_PROGRESS}) as flags,
                patch_local_sessions(_sessions(4), load_delay_s=0.1),
            ):
                # The first save turns the gate off while the import is still running.
                store.on_append = lambda _cid, _items: flags.discard(Feature.IMPORT_PROGRESS)
                async with pair:
                    events = await _stream(app)
                    await asyncio.sleep(0.05)  # let the stop frame reach the host's queue
                    return events, pair

        events, pair = asyncio.run(scenario())
        stops = [f for f in pair.to_host if isinstance(f, HostImportLocalProgressStopFrame)]
        assert len(stops) == 1
        assert events[-1]["event"] == "done" and events[-1]["imported"] == 4


class ImportTimeLimitTest(ImportPatchTestCase):
    def test_no_time_limit_is_set_by_default(self) -> None:
        assert imports_module._LOCAL_IMPORT_STREAM_DEADLINE_S is None

    def test_time_limit_is_a_retryable_import_code(self) -> None:
        assert ImportErrorCode.TIME_LIMIT_REACHED == "time_limit_reached"
        assert import_code_is_retryable(ImportErrorCode.TIME_LIMIT_REACHED) is True

    def test_the_deadline_ends_the_stream_with_a_time_limit_error_and_a_host_cancel(self) -> None:
        async def scenario() -> tuple[list[dict[str, Any]], TunnelPair]:
            pair = TunnelPair()
            app = imports_app(self.new_store(), host_registry=pair.registry, host=host_record())
            with (
                serving_features({Feature.IMPORT_SKIP_KNOWN}),
                mock.patch.object(imports_module, "_LOCAL_IMPORT_STREAM_DEADLINE_S", 0.35),
                patch_local_sessions(_sessions(6), load_delay_s=0.2),
            ):
                async with pair:
                    events = await _stream(app)
                    await asyncio.sleep(0.05)  # let the cancel reach the host's queue
                    return events, pair

        events, pair = asyncio.run(scenario())
        (error,) = [event for event in events if event["event"] == "error"]
        assert (error["code"], error["retryable"]) == (ImportErrorCode.TIME_LIMIT_REACHED, True)
        assert "time limit" in error["message"] and "run it again to continue" in error["message"]
        done = events[-1]
        assert done["event"] == "done" and done["complete"] is False
        assert 1 <= done["imported"] < 6
        assert [f for f in pair.to_host if isinstance(f, HostImportLocalCancelFrame)]

    def test_the_buffered_route_answers_the_time_limit_as_503(self) -> None:
        async def scenario() -> Any:
            pair = TunnelPair()
            app = imports_app(self.new_store(), host_registry=pair.registry, host=host_record())
            with (
                mock.patch.object(imports_module, "_LOCAL_IMPORT_STREAM_DEADLINE_S", 0.35),
                patch_local_sessions(_sessions(6), load_delay_s=0.2),
            ):
                async with pair:
                    async with client(app) as http:
                        return await http.post("/v1/imports/local", json=_stream_body())

        response = asyncio.run(scenario())
        assert response.status_code == 503, response.text
        error = response.json()["error"]
        assert error["code"] == ErrorCode.INTERNAL_ERROR
        assert (error["import_code"], error["retryable"]) == (
            ImportErrorCode.TIME_LIMIT_REACHED,
            True,
        )
        assert error["imported"] >= 1


class BufferedProgressTest(ImportPatchTestCase):
    def test_the_buffered_response_lists_only_the_imported_sessions(self) -> None:
        self.setattr(connect_module, "_IMPORT_PROGRESS_INTERVAL_S", 0.02)

        async def scenario() -> Any:
            pair = TunnelPair()
            app = imports_app(self.new_store(), host_registry=pair.registry, host=host_record())
            with (
                serving_features({Feature.IMPORT_PROGRESS}),
                patch_local_sessions(_sessions(2), load_delay_s=0.05),
            ):
                async with pair:
                    async with client(app) as http:
                        return await http.post("/v1/imports/local", json=_stream_body())

        response = asyncio.run(scenario())
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["imported"], len(body["sessions"])) == (2, 2)
        assert all(set(ref) == {"session_id", "title"} for ref in body["sessions"])


class ClosedStreamTest(ImportPatchTestCase):
    def test_closing_the_stream_early_sends_the_host_a_cancel_and_a_finished_one_does_not(
        self,
    ) -> None:
        async def run(finish: bool) -> list[Any]:
            sent: list[Any] = []
            host_conn = SimpleNamespace(host_id=HOST_ID, pending_import_local={})
            host_registry = SimpleNamespace(
                send_text=lambda _conn, text: sent.append(decode_host_frame(text))
            )
            stream = imports_module._stream_local_sessions_from_host(
                host_registry=host_registry,  # type: ignore[arg-type]
                host_conn=host_conn,  # type: ignore[arg-type]
                source="claude",
                limit=5,
            )
            first = asyncio.ensure_future(stream.__anext__())
            while not host_conn.pending_import_local:
                await asyncio.sleep(0)
            (queue,) = host_conn.pending_import_local.values()
            queue.put_nowait(("session", {"external_session_id": "s0", "items": []}))
            assert (await first)["external_session_id"] == "s0"
            if finish:
                queue.put_nowait(("done", {"status": "ok", "error": None}))
                assert [item async for item in stream] == []
            else:
                await stream.aclose()
            assert host_conn.pending_import_local == {}
            return sent

        with serving_features(set()):
            closed = asyncio.run(run(finish=False))
            finished = asyncio.run(run(finish=True))
        # The first frame sent is the import request itself, so only cancels are compared.
        cancels = [frame for frame in closed if isinstance(frame, HostImportLocalCancelFrame)]
        assert [frame.request_id for frame in cancels] == [
            frame.request_id for frame in closed if isinstance(frame, HostImportLocalFrame)
        ]
        assert not [frame for frame in finished if isinstance(frame, HostImportLocalCancelFrame)]


class ImportSkipKnownTest(ImportPatchTestCase):
    def setUp(self) -> None:
        super().setUp()
        imports_module._CONTINUE_SKIP_IDS.clear()
        self.addCleanup(imports_module._CONTINUE_SKIP_IDS.clear)

    def _interrupted_run(
        self, store: Any, sessions: dict[str, Any], features: set[Feature]
    ) -> set[str]:
        """Import until the deadline cuts it short; returns the ids it saved."""

        async def scenario() -> None:
            pair = TunnelPair()
            app = imports_app(store, host_registry=pair.registry, host=host_record())
            with (
                serving_features(features),
                mock.patch.object(imports_module, "_LOCAL_IMPORT_STREAM_DEADLINE_S", 0.35),
                patch_local_sessions(sessions, load_delay_s=0.2),
            ):
                async with pair:
                    events = await _stream(app)
            assert events[-1]["complete"] is False

        asyncio.run(scenario())
        return set(store.external)

    def _rerun(
        self, store: Any, sessions: dict[str, Any], features: set[Feature], **pair_kwargs: Any
    ) -> tuple[list[dict[str, Any]], TunnelPair]:
        async def scenario() -> tuple[list[dict[str, Any]], TunnelPair]:
            pair = TunnelPair(**pair_kwargs)
            app = imports_app(store, host_registry=pair.registry, host=host_record())
            with serving_features(features), patch_local_sessions(sessions):
                async with pair:
                    events = await _stream(app)
                    return events, pair

        return asyncio.run(scenario())

    def test_a_rerun_skips_the_remembered_sessions_the_store_still_has(self) -> None:
        store = self.new_store()
        sessions = _sessions(4)
        saved = self._interrupted_run(store, sessions, {Feature.IMPORT_SKIP_KNOWN})
        assert 1 <= len(saved) < 4

        events, pair = self._rerun(store, sessions, {Feature.IMPORT_SKIP_KNOWN})
        (request,) = _requests(pair)
        assert set(request.skip_external_session_ids) == saved
        done = events[-1]
        assert (done["complete"], done["already_imported"], done["imported"]) == (
            True,
            len(saved),
            4 - len(saved),
        )

    def test_a_remembered_session_deleted_since_is_read_again(self) -> None:
        store = self.new_store()
        sessions = _sessions(4)
        saved = self._interrupted_run(store, sessions, {Feature.IMPORT_SKIP_KNOWN})
        victim = sorted(saved)[0]

        async def delete() -> None:
            await store.delete_conversation(store.external[victim])

        asyncio.run(delete())
        events, pair = self._rerun(store, sessions, {Feature.IMPORT_SKIP_KNOWN})
        (request,) = _requests(pair)
        assert set(request.skip_external_session_ids) == saved - {victim}
        done = events[-1]
        assert done["already_imported"] == len(saved) - 1
        assert done["imported"] == 4 - (len(saved) - 1)
        assert victim in store.external

    def test_gate_off_sends_no_skip_list_and_probes_no_remembered_id(self) -> None:
        store = self.new_store()
        sessions = _sessions(4)
        saved = self._interrupted_run(store, sessions, {Feature.IMPORT_SKIP_KNOWN})
        probe = mock.patch.object(
            store, "existing_external_session_ids", wraps=store.existing_external_session_ids
        )
        with probe as probed:
            events, pair = self._rerun(store, sessions, set())
        probed.assert_not_called()
        (request,) = _requests(pair)
        assert request.skip_external_session_ids == []
        # The host reads everything again and the server dedupes what it already has.
        assert events[-1]["already_imported"] == len(saved)

    def test_a_host_without_the_capability_gets_no_skip_list_and_no_probe(self) -> None:
        store = self.new_store()
        sessions = _sessions(4)
        saved = self._interrupted_run(store, sessions, {Feature.IMPORT_SKIP_KNOWN})
        probe = mock.patch.object(
            store, "existing_external_session_ids", wraps=store.existing_external_session_ids
        )
        with probe as probed:
            events, pair = self._rerun(
                store, sessions, {Feature.IMPORT_SKIP_KNOWN}, legacy_host=True
            )
        probed.assert_not_called()
        (request,) = _requests(pair)
        assert request.skip_external_session_ids == []
        assert events[-1]["already_imported"] == len(saved)

    def test_remembered_ids_are_newest_first_and_capped(self) -> None:
        ids = [f"s{i}" for i in range(imports_module.MAX_IMPORT_SKIP_IDS + 50)]
        imports_module._remember_continue_skip_ids(None, HOST_ID, ids)
        remembered = imports_module._continue_skip_ids(None, HOST_ID)
        assert len(remembered) == imports_module.MAX_IMPORT_SKIP_IDS
        assert remembered[0] == ids[-1]

    def test_a_store_without_the_probe_trusts_no_remembered_id(self) -> None:
        class _NoProbe:
            def existing_external_session_ids(self, ids: list[str]) -> set[str]:
                raise NotImplementedError

        assert asyncio.run(imports_module._still_imported_ids(_NoProbe(), ["s0"])) == []  # type: ignore[arg-type]
