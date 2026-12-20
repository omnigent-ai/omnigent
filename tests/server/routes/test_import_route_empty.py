"""Empty sessions are counted as skipped, not failed, on the import stream and buffered route.

A session with no history is reported by the host as ``session_empty``; hosts
that predate the code send only the loader's text, which the server classifies
the same way.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from omnigent.host.frames import HostImportLocalDoneFrame
from omnigent.server.routes import imports as imports_module
from omnigent.session_import.models import SessionImportEmptyError, SessionImportNotFoundError
from tests._helpers.import_host_harness import (
    HOST_ID,
    ImportPatchTestCase,
    ImportTestStore,
    TunnelPair,
    client,
    host_record,
    imports_app,
    local_session,
    ndjson,
    patch_local_sessions,
)


class StreamEmptyTest(ImportPatchTestCase):
    """Server + host over a real tunnel: what each side reports for empty sessions."""

    def _run(
        self, sessions: dict[str, Any], *, buffered: bool = False, legacy_host: bool = False
    ) -> tuple[httpx.Response, ImportTestStore, TunnelPair]:
        async def scenario() -> tuple[httpx.Response, ImportTestStore, TunnelPair]:
            store = self.new_store()
            pair = TunnelPair(legacy_host=legacy_host)
            app = imports_app(store, host_registry=pair.registry, host=host_record())
            with patch_local_sessions(sessions):
                async with pair:
                    async with client(app) as http:
                        response = await http.post(
                            "/v1/imports/local" if buffered else "/v1/imports/local/stream",
                            json={"host_id": f"host_{HOST_ID}", "source": "all", "limit": 25},
                        )
            return response, store, pair

        response, store, pair = asyncio.run(scenario())
        assert response.status_code == 200, response.text
        return response, store, pair

    @staticmethod
    def _sessions() -> dict[str, Any]:
        return {
            "good-1": local_session("good-1"),
            "empty-1": SessionImportEmptyError(
                "Codex session 'empty-1' has no importable history"
            ),
            "bad-1": OSError("disk"),
            "empty-2": SessionImportEmptyError(
                "Codex session 'empty-2' has no importable history"
            ),
        }

    def test_stream_reports_empty_sessions_as_skipped(self) -> None:
        response, store, _pair = self._run(self._sessions())
        events = ndjson(response)
        done = events[-1]
        assert done["event"] == "done"
        assert (done["imported"], done["already_imported"], done["failed"], done["skipped"]) == (
            1,
            0,
            1,
            2,
        )
        assert done["complete"] is True
        assert len(store.conversations) == 1
        # Clients that predate `skipped` read only `failed` events and
        # `failures`, so the empty sessions never show up as errors there.
        failed = [e for e in events if e["event"] == "failed"]
        assert [e["external_session_id"] for e in failed] == ["bad-1"]
        assert [f["external_session_id"] for f in done["failures"]] == ["bad-1"]
        skipped = [e for e in events if e["event"] == "skipped"]
        assert sorted(e["external_session_id"] for e in skipped) == ["empty-1", "empty-2"]
        for entry in [*skipped, *done["skipped_sessions"]]:
            assert entry["code"] == "session_empty"
            assert entry["retryable"] is False
            assert entry["error_id"] is None
            assert entry["reason"].endswith("has no importable history")
        assert len(done["skipped_sessions"]) == done["skipped"]
        # Skipped lines follow the failures, before `done`.
        kinds = [e["event"] for e in events]
        assert kinds.index("failed") < kinds.index("skipped") < kinds.index("done")

    def test_old_host_text_only_failures_are_classified_as_skipped(self) -> None:
        # Hosts that predate SessionImportEmptyError raise the plain not-found
        # error and send only its text.
        sessions = {
            "good-1": local_session("good-1"),
            "empty-1": SessionImportNotFoundError(
                "Codex session 'empty-1' has no importable history"
            ),
            "gone-1": SessionImportNotFoundError("Codex session 'gone-1' was not found"),
        }
        response, _store, pair = self._run(sessions, legacy_host=True)
        (host_done,) = [f for f in pair.host_frames() if isinstance(f, HostImportLocalDoneFrame)]
        assert all("code" not in f for f in host_done.failures)
        done = ndjson(response)[-1]
        assert (done["imported"], done["failed"], done["skipped"]) == (1, 1, 1)
        assert [f["external_session_id"] for f in done["skipped_sessions"]] == ["empty-1"]
        assert done["skipped_sessions"][0]["code"] == "session_empty"
        assert [f["code"] for f in done["failures"]] == ["session_unreadable"]

    def test_only_empty_sessions_is_a_complete_import_with_nothing_failed(self) -> None:
        sessions = {
            "empty-1": SessionImportEmptyError("Codex session 'empty-1' has no importable history")
        }
        response, store, _pair = self._run(sessions)
        done = ndjson(response)[-1]
        assert (done["imported"], done["failed"], done["skipped"], done["complete"]) == (
            0,
            0,
            1,
            True,
        )
        assert done["failures"] == []
        assert store.conversations == {}

    def test_host_frame_with_no_items_is_skipped_not_stored(self) -> None:
        sessions = {
            "good-1": local_session("good-1"),
            "blank-1": local_session("blank-1", items=0),
        }
        response, store, _pair = self._run(sessions)
        done = ndjson(response)[-1]
        assert (done["imported"], done["failed"], done["skipped"]) == (1, 0, 1)
        assert [f["external_session_id"] for f in done["skipped_sessions"]] == ["blank-1"]
        assert done["skipped_sessions"][0]["code"] == "session_empty"
        assert len(store.conversations) == 1

    def test_buffered_endpoint_reports_skipped_sessions(self) -> None:
        response, _store, _pair = self._run(self._sessions(), buffered=True)
        body = response.json()
        assert (body["imported"], body["failed"], body["skipped"]) == (1, 1, 2)
        assert [f["external_session_id"] for f in body["failures"]] == ["bad-1"]
        assert sorted(f["external_session_id"] for f in body["skipped_sessions"]) == [
            "empty-1",
            "empty-2",
        ]

    def test_outcome_log_counts_skipped(self) -> None:
        with self.assertLogs(imports_module._logger.name, level="INFO") as logs:
            self._run(self._sessions())
        (finished,) = [
            r for r in logs.records if "Local session import finished" in r.getMessage()
        ]
        assert finished.getMessage().endswith("imported=1 already_imported=0 failed=1 skipped=2")
