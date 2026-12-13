"""Server-side import fixes: abandoned-partial recheck, the bounded continue-skip cache,
time-limit wording for a host that cannot skip known sessions, and stream progress.
"""

from __future__ import annotations

import asyncio
import itertools
import time
import types
import unittest
from typing import Any, cast

import cachetools
import httpx

from omnigent.host.frames import HostImportLocalFrame
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes import imports as imports_module
from omnigent.session_import.errors import ImportErrorCode
from tests._helpers.import_host_harness import (
    HOST_ID,
    FakeConversationStore,
    ImportPatchTestCase,
    TunnelPair,
    client,
    host_record,
    imports_app,
    local_session,
    message_item,
    ndjson,
    patch_local_sessions,
)

_EXT = "ext-1"
_CID = imports_module._import_conversation_id("claude", _EXT)


def _cli_body() -> dict[str, Any]:
    return {
        "source": "claude",
        "external_session_id": _EXT,
        "workspace": "/repo",
        "items": [
            {
                "type": "message",
                "response_id": "r1",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            }
        ],
    }


def _requests(pair: TunnelPair) -> list[HostImportLocalFrame]:
    return [f for f in pair.to_host if isinstance(f, HostImportLocalFrame)]


class AbandonedPartialRecheckTest(ImportPatchTestCase):
    def _seed_abandoned_partial(self, store: FakeConversationStore) -> None:
        store.create_conversation(conversation_id=_CID, title="partial")
        store.conversations[_CID].created_at = int(time.time()) - 3600
        store.items[_CID] = [message_item("old")]

    def test_a_partial_replaced_while_it_was_judged_is_kept(self) -> None:
        store = FakeConversationStore()
        self._seed_abandoned_partial(store)
        original_get = store.get_conversation
        calls = 0

        def _get(conversation_id: str) -> Any:
            # The first read judges the partial; before the delete re-reads it,
            # a concurrent import replaces it with a complete row.
            nonlocal calls
            calls += 1
            if calls == 2:
                fresh = types.SimpleNamespace(
                    id=_CID,
                    created_at=int(time.time()),
                    external_session_id=_EXT,
                    parent_conversation_id=None,
                )
                store.conversations[_CID] = fresh
                store.external[_EXT] = _CID
            return original_get(conversation_id)

        store.get_conversation = _get  # type: ignore[method-assign]

        async def scenario() -> httpx.Response:
            app = imports_app(store, host_registry=HostRegistry(), host=host_record())
            async with client(app) as http:
                return await http.post("/v1/imports", json=_cli_body())

        response = asyncio.run(scenario())
        assert response.status_code == 409, response.text
        assert response.json()["error"]["import_code"] == ImportErrorCode.ALREADY_IMPORTED
        assert store.deleted == []
        assert store.conversations[_CID].external_session_id == _EXT

    def test_an_unchanged_abandoned_partial_is_still_replaced(self) -> None:
        store = FakeConversationStore()
        self._seed_abandoned_partial(store)

        async def scenario() -> httpx.Response:
            app = imports_app(store, host_registry=HostRegistry(), host=host_record())
            async with client(app) as http:
                return await http.post("/v1/imports", json=_cli_body())

        response = asyncio.run(scenario())
        assert response.status_code == 201, response.text
        assert store.deleted == [_CID]


class ContinueSkipCacheTest(ImportPatchTestCase):
    def test_cache_is_a_bounded_ttl_cache(self) -> None:
        for index in range(imports_module._CONTINUE_SKIP_MAX_ENTRIES + 10):
            imports_module._remember_continue_skip_ids(None, f"host-{index}", ["s0"])
        backing = imports_module._CONTINUE_SKIP_IDS._backing
        assert isinstance(backing, cachetools.TTLCache)
        assert len(backing) == imports_module._CONTINUE_SKIP_MAX_ENTRIES
        assert imports_module._continue_skip_ids(None, "host-0") == []

    def test_ids_are_found_under_any_spelling_of_the_host_id(self) -> None:
        imports_module._remember_continue_skip_ids(None, HOST_ID, ["s0"])

        async def scenario() -> None:
            pair = TunnelPair()
            app = imports_app(
                FakeConversationStore(), host_registry=pair.registry, host=host_record()
            )
            with patch_local_sessions({"s1": local_session("s1")}):
                async with pair:
                    async with client(app) as http:
                        response = await http.post(
                            "/v1/imports/local/stream",
                            json={"host_id": f"host_{HOST_ID}", "source": "all", "limit": 10},
                        )
            assert response.status_code == 200, response.text
            assert _requests(pair)[-1].skip_external_session_ids == ["s0"]

        asyncio.run(scenario())


class TimeLimitWordingTest(unittest.TestCase):
    def test_a_host_that_cannot_skip_is_told_to_import_fewer(self) -> None:
        error = imports_module._interrupted_import_error(
            imports_module._time_limit_error(),
            host=host_record(),
            processed=3,
            imported=3,
            total=10,
            host_skips_known=False,
        )
        assert error.import_code == ImportErrorCode.TIME_LIMIT_REACHED
        assert "Import fewer sessions at a time" in error.message
        assert "run it again" not in error.message

    def test_a_capable_host_is_told_to_run_it_again(self) -> None:
        error = imports_module._interrupted_import_error(
            imports_module._time_limit_error(),
            host=host_record(),
            processed=3,
            imported=3,
            total=10,
        )
        assert "run it again to continue" in error.message

    def test_capability_is_read_from_the_hello(self) -> None:
        capable = types.SimpleNamespace(
            hello=types.SimpleNamespace(capabilities=["import_skip_known"])
        )
        legacy = types.SimpleNamespace(hello=types.SimpleNamespace(capabilities=None))
        assert imports_module._host_skips_known(capable)
        assert not imports_module._host_skips_known(legacy)


class StreamPolishTest(ImportPatchTestCase):
    def test_repeated_progress_counts_are_dropped(self) -> None:
        async def scenario() -> list[dict[str, Any]]:
            pair = TunnelPair()
            app = imports_app(
                FakeConversationStore(), host_registry=pair.registry, host=host_record()
            )
            sessions = {f"s{i}": local_session(f"s{i}") for i in range(3)}
            with patch_local_sessions(sessions):
                async with pair:
                    async with client(app) as http:
                        response = await http.post(
                            "/v1/imports/local/stream",
                            json={"host_id": HOST_ID, "source": "all", "limit": 10},
                        )
            return ndjson(response)

        events = asyncio.run(scenario())
        progress = [(e["done"], e["total"]) for e in events if e["event"] == "progress"]
        assert progress, events
        assert all(a != b for a, b in itertools.pairwise(progress)), progress
        assert events[-1]["imported"] == 3

    def test_a_host_that_just_dropped_reads_just_now(self) -> None:
        error = imports_module._host_offline_error(cast(Any, host_record(age_s=1)))
        assert "(last seen just now)" in error.message
        assert cast(int, error.details["last_seen_seconds"]) <= 1
        older = imports_module._host_offline_error(cast(Any, host_record(age_s=120)))
        assert "last seen 2 min ago" in older.message


if __name__ == "__main__":
    unittest.main()
