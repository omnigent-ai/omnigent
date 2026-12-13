"""Failed imports reach the logs and the audit envelope, since the stream answers 200 first.
Its finish event carries the outcome; buffered and non-streaming routes carry the import code.
"""

from __future__ import annotations

import asyncio
import logging
import time
import unittest
from typing import Any

import httpx

from omnigent.debug_logging import current_request_audit_attrs, reset_request_audit_attrs
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes import imports as imports_module
from omnigent.session_import.errors import ImportErrorCode
from tests._helpers.import_host_harness import (
    HOST_ID,
    ImportPatchTestCase,
    ImportTestStore,
    TunnelPair,
    client,
    host_record,
    imports_app,
    local_session,
    patch_local_sessions,
)


def _events(records: list[logging.LogRecord], name: str) -> list[dict[str, Any]]:
    return [
        dict(getattr(record, "attributes", {}))
        for record in records
        if getattr(record, "event_name", None) == name
    ]


def _fail_append_for(store: ImportTestStore, external_id: str) -> None:
    target = imports_module._import_conversation_id("claude", external_id)

    def on_append(conversation_id: str, _items: list[Any]) -> None:
        if conversation_id == target:
            raise RuntimeError("storage blew up")

    store.on_append = on_append


async def _post(app: Any, path: str) -> Any:
    async with client(app) as http:
        return await http.post(path, json={"host_id": HOST_ID, "source": "all", "limit": 10})


class ServerImportOutcomeTest(ImportPatchTestCase):
    def test_stream_records_tally_and_each_failure_code(self) -> None:
        store = self.new_store()
        _fail_append_for(store, "s1")
        sessions = {f"s{i}": local_session(f"s{i}") for i in range(3)}
        pair = TunnelPair()
        app = imports_app(store, host_registry=pair.registry, host=host_record())

        async def scenario() -> None:
            with patch_local_sessions(sessions):
                async with pair:
                    await _post(app, "/v1/imports/local/stream")

        with self.assertLogs(imports_module.__name__, level=logging.INFO) as logs:
            asyncio.run(scenario())
        (finished,) = _events(logs.records, "import_local_finished")
        assert finished["route"] == "imports_local_stream"
        assert finished["outcome"] == "partial"
        assert (finished["imported"], finished["failed"], finished["total"]) == (2, 1, 3)
        assert finished["failure_codes"] == f"{ImportErrorCode.INTERNAL}:1"
        assert finished["code"] is None
        (failed,) = _events(logs.records, "import_session_failed")
        assert (failed["code"], failed["external_session_id"], failed["retryable"]) == (
            ImportErrorCode.INTERNAL,
            "s1",
            True,
        )

    def test_whole_import_error_is_recorded_with_its_code(self) -> None:
        pair = TunnelPair()
        pair.conn.last_frame_monotonic = time.monotonic() - 10_000  # silent: host_unreachable
        app = imports_app(
            self.new_store(),
            host_registry=pair.registry,
            host=host_record(),
            ping_interval_s=60.0,
        )
        with self.assertLogs(imports_module.__name__, level=logging.INFO) as logs:
            asyncio.run(_post(app, "/v1/imports/local/stream"))
        (finished,) = _events(logs.records, "import_local_finished")
        assert finished["outcome"] == "error"
        assert finished["code"] == ImportErrorCode.HOST_UNREACHABLE
        assert str(finished["error_id"]).startswith("err_")

    def test_buffered_route_puts_the_import_code_on_the_audit_envelope(self) -> None:
        pair = TunnelPair()
        pair.conn.last_frame_monotonic = time.monotonic() - 10_000
        app = imports_app(
            self.new_store(),
            host_registry=pair.registry,
            host=host_record(),
            ping_interval_s=60.0,
        )

        async def scenario() -> dict[str, str]:
            reset_request_audit_attrs()  # what the server middleware does per request
            await _post(app, "/v1/imports/local")
            return current_request_audit_attrs()

        with self.assertLogs(imports_module.__name__, level=logging.INFO):
            attrs = asyncio.run(scenario())
        assert attrs["import_code"] == ImportErrorCode.HOST_UNREACHABLE
        assert attrs["error_id"].startswith("err_")
        assert attrs["imported"] == "0"

    def test_cli_import_failures_reach_the_audit_envelope(self) -> None:
        store = self.new_store()

        def on_append(_conversation_id: str, _items: list[Any]) -> None:
            raise RuntimeError("unclassified storage failure")

        store.on_append = on_append
        app = imports_app(store, host_registry=HostRegistry(), host=host_record())
        body = {
            "source": "claude",
            "external_session_id": "ext",
            "items": [
                {"type": "message", "response_id": "r", "data": {"role": "user", "content": []}}
            ],
        }

        async def scenario() -> dict[str, str]:
            reset_request_audit_attrs()
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
                await http.post("/v1/imports", json=body)
            return current_request_audit_attrs()

        assert asyncio.run(scenario())["import_code"] == ImportErrorCode.INTERNAL


if __name__ == "__main__":
    unittest.main()
