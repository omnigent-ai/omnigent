"""A host that cannot list its sessions fails the import once, with its own message.

The host's text reaches the stream and buffered route, and the failure is not
retried, since re-reading the same transcripts fails the same way.
"""

from __future__ import annotations

import asyncio
import json
from unittest import mock

import httpx

from omnigent.session_import import local as local_module
from omnigent.session_import.errors import ImportErrorCode, import_code_is_retryable
from tests._helpers.import_host_harness import (
    HOST_ID,
    FakeConversationStore,
    ImportPatchTestCase,
    TunnelPair,
    client,
    host_record,
    imports_app,
    ndjson,
)


class HostReadFailureTest(ImportPatchTestCase):
    """A host's whole-import error is classified, keeps its message, no retry."""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(
            mock.patch.object(
                local_module,
                "list_recent_local_session_ids",
                side_effect=RuntimeError("/home/x boom"),
            )
        )

    def _post(self, path: str) -> httpx.Response:
        async def scenario() -> httpx.Response:
            pair = TunnelPair()
            app = imports_app(
                FakeConversationStore(), host_registry=pair.registry, host=host_record()
            )
            async with pair:
                async with client(app) as http:
                    return await http.post(
                        path, json={"host_id": f"host_{HOST_ID}", "source": "codex", "limit": 5}
                    )

        return asyncio.run(scenario())

    def test_stream_error_keeps_the_hosts_message(self) -> None:
        assert import_code_is_retryable(ImportErrorCode.HOST_READ_FAILED) is False
        response = self._post("/v1/imports/local/stream")
        assert response.status_code == 200, response.text
        events = ndjson(response)
        (error,) = [e for e in events if e["event"] == "error"]
        assert error["code"] == "host_read_failed"
        assert error["retryable"] is False
        assert error["message"] == "Codex sessions could not be listed on this machine."
        assert "stopped unexpectedly" not in json.dumps(events)
        assert "/home/x" not in json.dumps(events)
        assert events[-1]["event"] == "done" and events[-1]["complete"] is False

    def test_buffered_error_keeps_the_hosts_message(self) -> None:
        response = self._post("/v1/imports/local")
        body = response.json()["error"]
        assert body["import_code"] == "host_read_failed"
        assert body["retryable"] is False
        assert body["message"] == "Codex sessions could not be listed on this machine."
