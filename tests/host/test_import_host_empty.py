"""The host's done frame carries empty sessions as ``session_empty`` failures.

The per-session code is what lets a current server count them as skipped; the
failed tally keeps them visible to a server that predates the code.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from omnigent.host.frames import HostImportLocalDoneFrame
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
    patch_local_sessions,
)


class StreamEmptyTest(ImportPatchTestCase):
    """Server + host over a real tunnel: what each side reports for empty sessions."""

    def _run(
        self, sessions: dict[str, Any], *, buffered: bool = False, legacy_host: bool = False
    ) -> tuple[httpx.Response, FakeConversationStore, TunnelPair]:
        async def scenario() -> tuple[httpx.Response, FakeConversationStore, TunnelPair]:
            store = FakeConversationStore()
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

    def test_host_still_counts_empty_sessions_as_failed_for_older_servers(self) -> None:
        _response, _store, pair = self._run(self._sessions())
        (done,) = [f for f in pair.host_frames() if isinstance(f, HostImportLocalDoneFrame)]
        # A server that predates `session_empty` reads `failed`/`failures` only.
        assert done.failed == 3
        codes = {f["external_session_id"]: f.get("code") for f in done.failures}
        assert codes == {"empty-1": "session_empty", "bad-1": None, "empty-2": "session_empty"}
        assert all(isinstance(f["reason"], str) and f["reason"] for f in done.failures)
