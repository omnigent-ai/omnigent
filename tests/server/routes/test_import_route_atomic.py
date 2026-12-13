"""Session import is all-or-nothing: an interrupted import never reads as done.

The external id (the dedupe key) is written last, writes are shielded and rolled
back on cancellation, and a row a dead request left is never replaced.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
import unittest
from typing import Any

import httpx

from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes import imports as imports_module
from omnigent.stores.conversation_store import ConversationAlreadyExistsError
from tests._helpers.import_host_harness import (
    HOST_ID,
    FakeConversationStore,
    FakePermissionStore,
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


def _cli_body(**overrides: Any) -> dict[str, Any]:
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
        **overrides,
    }


async def _post_cli(
    store: FakeConversationStore,
    *,
    permissions: FakePermissionStore | None = None,
    user_id: str | None = None,
    **overrides: Any,
) -> httpx.Response:
    app = imports_app(
        store,
        host_registry=HostRegistry(),
        host=host_record(),
        permission_store=permissions,
        user_id=user_id,
    )
    async with client(app) as http:
        return await http.post("/v1/imports", json=_cli_body(**overrides))


def _text_items(text: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "message",
            "response_id": f"r-{text}",
            "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
        }
    ]


async def _wait_until(predicate: Any, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


def _leftover(store: FakeConversationStore, *, age_s: int, external: bool, items: int) -> None:
    """Seed the conversation a dead import request left behind."""
    store.create_conversation(conversation_id=_CID, title="partial")
    store.conversations[_CID].created_at = int(time.time()) - age_s
    if items:
        store.items[_CID] = [message_item(f"old {i}") for i in range(items)]
    if external:
        store.set_external_session_id(_CID, _EXT)


class AtomicImportTest(ImportPatchTestCase):
    # ── write order ──────────────────────────────────────────────────────────

    def test_external_id_is_written_after_items_and_labels(self) -> None:
        store = FakeConversationStore()
        seen: list[str] = []

        def on_append(conversation_id: str, _items: list[Any]) -> None:
            # Not yet findable by the dedupe lookup while items land.
            assert store.find_conversation_by_external_session_id(_EXT) is None
            seen.append("append")

        def on_set_external(conversation_id: str, _value: str) -> None:
            assert getattr(store.conversations[conversation_id], "labels", None)
            seen.append("external")

        store.on_append = on_append
        store.on_set_external = on_set_external
        response = asyncio.run(_post_cli(store))
        assert response.status_code == 201, response.text
        assert seen == ["append", "external"]

    # ── cancellation ─────────────────────────────────────────────────────────

    def test_cancel_mid_persist_leaves_nothing_and_reimport_succeeds(self) -> None:
        async def scenario() -> None:
            store = FakeConversationStore()
            entered = threading.Event()
            release = threading.Event()

            def slow_append(_conversation_id: str, _items: list[Any]) -> None:
                entered.set()
                release.wait(timeout=10)

            store.on_append = slow_append
            request = asyncio.create_task(_post_cli(store))
            await _wait_until(entered.is_set)
            request.cancel()  # the client went away mid-write
            try:  # noqa: SIM105
                await request
            except asyncio.CancelledError:
                pass
            # A whole-loop shutdown also cancels the write and its cleanup. The append is
            # still running in its thread; nothing is deleted under it, and the rollback
            # runs once it finishes.
            for task in asyncio.all_tasks():
                if task is not asyncio.current_task():
                    task.cancel()
            await asyncio.sleep(0.05)
            assert _CID in store.conversations
            release.set()
            await _wait_until(lambda: _CID not in store.conversations)
            assert store.find_conversation_by_external_session_id(_EXT) is None
            assert store.items == {}

            store.on_append = None
            again = await _post_cli(store)
            assert again.status_code == 201, again.text
            assert store.find_conversation_by_external_session_id(_EXT) is not None

        asyncio.run(scenario())

    def test_forced_retry_waits_for_a_cancelled_attempt_to_settle(self) -> None:
        # The cancelled attempt's append is still held when the forced retry starts.
        # The retry must wait for that write and its cleanup, or the cleanup would
        # delete the row the retry creates under the same deterministic id.
        async def scenario() -> None:
            store = FakeConversationStore()
            permissions = FakePermissionStore()
            entered = threading.Event()
            release = threading.Event()

            def slow_append(_conversation_id: str, _items: list[Any]) -> None:
                entered.set()
                release.wait(timeout=10)

            store.on_append = slow_append
            first = asyncio.create_task(
                _post_cli(
                    store,
                    permissions=permissions,
                    user_id="alice",
                    items=_text_items("first"),
                )
            )
            await _wait_until(entered.is_set)
            first.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await first
            store.on_append = None
            retry = asyncio.create_task(
                _post_cli(
                    store,
                    permissions=permissions,
                    user_id="alice",
                    force=True,
                    items=_text_items("second"),
                )
            )
            await asyncio.sleep(0.2)
            assert not retry.done()
            release.set()
            response = await retry
            assert response.status_code == 201, response.text
            kept = store.find_conversation_by_external_session_id(_EXT)
            assert kept is not None
            assert kept.id == response.json()["session_id"]
            assert [item.data.content[0]["text"] for item in store.items[kept.id]] == ["second"]
            assert permissions.check_access("alice", kept.id, LEVEL_OWNER)

        asyncio.run(scenario())

    def test_forced_retry_waits_for_a_cancelled_host_save_to_settle(self) -> None:
        # The same holds when the cancelled attempt was a host-mediated save.
        async def scenario() -> None:
            store = FakeConversationStore()
            permissions = FakePermissionStore()
            entered = threading.Event()
            release = threading.Event()
            s1 = imports_module._import_conversation_id("claude", "s1")

            def on_append(conversation_id: str, _items: list[Any]) -> None:
                if conversation_id == s1:
                    entered.set()
                    release.wait(timeout=10)

            store.on_append = on_append
            pair = TunnelPair()
            app = imports_app(store, host_registry=pair.registry, host=host_record())
            app.state.import_save_concurrency = lambda: 1
            with patch_local_sessions({"s1": local_session("s1")}):
                async with pair:
                    async with client(app) as http:
                        request = asyncio.create_task(
                            http.post(
                                "/v1/imports/local/stream",
                                json={"host_id": HOST_ID, "source": "all", "limit": 10},
                            )
                        )
                        await _wait_until(entered.is_set)
                        request.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await request
                    retry = asyncio.create_task(
                        _post_cli(
                            store,
                            permissions=permissions,
                            user_id="alice",
                            external_session_id="s1",
                            force=True,
                            items=_text_items("second"),
                        )
                    )
                    await asyncio.sleep(0.2)
                    assert not retry.done()
                    release.set()
                    response = await retry
            assert response.status_code == 201, response.text
            kept = store.find_conversation_by_external_session_id("s1")
            assert kept is not None and kept.id == s1
            assert [item.data.content[0]["text"] for item in store.items[s1]] == ["second"]
            assert permissions.check_access("alice", s1, LEVEL_OWNER)

        asyncio.run(scenario())

    def test_cancelled_stream_rolls_back_only_the_session_in_flight(self) -> None:
        async def scenario() -> None:
            store = FakeConversationStore()
            entered = threading.Event()
            release = threading.Event()
            s1 = imports_module._import_conversation_id("claude", "s1")

            def on_append(conversation_id: str, _items: list[Any]) -> None:
                if conversation_id == s1:
                    entered.set()
                    release.wait(timeout=10)

            store.on_append = on_append
            pair = TunnelPair()
            app = imports_app(store, host_registry=pair.registry, host=host_record())
            # Serial, so s0 is still unread when s1 blocks (concurrent saves are
            # tested separately).
            app.state.import_save_concurrency = lambda: 1
            sessions = {f"s{i}": local_session(f"s{i}") for i in range(3)}
            # Host order is oldest first: s2, s1, s0.
            with patch_local_sessions(sessions):
                async with pair:
                    async with client(app) as http:
                        request = asyncio.create_task(
                            http.post(
                                "/v1/imports/local/stream",
                                json={"host_id": HOST_ID, "source": "all", "limit": 10},
                            )
                        )
                        await _wait_until(entered.is_set)
                        request.cancel()
                        try:  # noqa: SIM105
                            await request
                        except asyncio.CancelledError:
                            pass
                    release.set()
                    await _wait_until(lambda: s1 not in store.conversations)
            assert store.find_conversation_by_external_session_id("s2") is not None
            assert store.find_conversation_by_external_session_id("s1") is None
            assert store.find_conversation_by_external_session_id("s0") is None

        asyncio.run(scenario())

    # ── leftovers from a dead request ────────────────────────────────────────

    def test_a_half_written_import_is_not_replaced(self) -> None:
        # The import id is deterministic, so a row a dead request left reads as
        # already imported rather than being deleted and recreated by this import.
        store = FakeConversationStore()
        _leftover(store, age_s=3600, external=False, items=5)
        response = asyncio.run(_post_cli(store))
        assert response.status_code == 409, response.text
        assert store.deleted == []
        assert len(store.items[_CID]) == 5

    def test_complete_import_is_still_a_duplicate(self) -> None:
        store = FakeConversationStore()
        _leftover(store, age_s=3600, external=True, items=3)
        assert asyncio.run(_post_cli(store)).status_code == 409

    def test_native_session_with_the_same_external_id_is_never_replaced(self) -> None:
        store = FakeConversationStore()
        store.create_conversation(conversation_id="conv_native", title="native run")
        store.conversations["conv_native"].created_at = int(time.time()) - 3600
        store.set_external_session_id("conv_native", _EXT)
        assert asyncio.run(_post_cli(store)).status_code == 409
        assert "conv_native" in store.conversations


class DuplicateImportTest(ImportPatchTestCase):
    def test_duplicate_409_names_the_existing_session(self) -> None:
        store = FakeConversationStore()
        _leftover(store, age_s=3600, external=True, items=3)
        response = asyncio.run(_post_cli(store))
        assert response.status_code == 409
        error = response.json()["error"]
        # Old clients key on the global code and message; new ones on the rest.
        assert error["code"] == "conflict"
        assert error["message"] == f"This claude session already exists as {_CID}"
        assert (error["import_code"], error["session_id"], error["retryable"]) == (
            "already_imported",
            _CID,
            False,
        )

    def test_create_race_is_already_imported_not_a_failure(self) -> None:
        # Lost the race to a concurrent import of the same session: the
        # deterministic id exists but the dedupe lookup ran before it was findable.
        store = FakeConversationStore()
        sid = "s0"
        cid = imports_module._import_conversation_id("claude", sid)
        store.create_conversation(conversation_id=cid, title="in flight")

        async def scenario() -> list[dict[str, Any]]:
            pair = TunnelPair()
            app = imports_app(store, host_registry=pair.registry, host=host_record())
            with patch_local_sessions({sid: local_session(sid)}):
                async with pair:
                    async with client(app) as http:
                        response = await http.post(
                            "/v1/imports/local/stream",
                            json={"host_id": HOST_ID, "source": "all", "limit": 10},
                        )
            return ndjson(response)

        done = asyncio.run(scenario())[-1]
        assert (done["imported"], done["already_imported"], done["failed"]) == (0, 1, 0)
        assert cid in store.conversations  # the in-flight import is untouched


class _StoreAssignedIdStore(FakeConversationStore):
    """A store that assigns its own ids: create ignores the requested id and assigns
    its own (a decimal node id), and later writes reject any id it never issued."""

    def __init__(self) -> None:
        super().__init__()
        self.requested: list[str | None] = []
        self.writes: list[tuple[str, str]] = []
        self._next_node_id = 4_100_000_000_000_001

    def create_conversation(self, **kwargs: Any) -> Any:
        self.requested.append(kwargs.get("conversation_id"))
        assigned = str(self._next_node_id)
        self._next_node_id += 1
        return super().create_conversation(**{**kwargs, "conversation_id": assigned})

    def _write(self, method: str, conversation_id: str) -> None:
        if conversation_id not in self.conversations:
            raise KeyError(f"{method}: no conversation {conversation_id}")
        self.writes.append((method, conversation_id))

    def append(self, conversation_id: str, items: list[Any]) -> list[Any]:
        self._write("append", conversation_id)
        return super().append(conversation_id, items)

    def set_labels(self, conversation_id: str, labels: dict[str, str]) -> None:
        self._write("set_labels", conversation_id)
        super().set_labels(conversation_id, labels)

    def set_external_session_id(self, conversation_id: str, external_session_id: str) -> None:
        self._write("set_external_session_id", conversation_id)
        super().set_external_session_id(conversation_id, external_session_id)


class _Int64IdPermissions(FakePermissionStore):
    """A grant binds the id as an int64 node id, as a node-keyed grant table does."""

    def grant(self, user_id: str, conversation_id: str, level: int) -> None:
        node_id = int(conversation_id)  # the hex import id fails here, as in prod
        if not 0 < node_id < 2**63:
            raise ValueError("Value out of range")
        super().grant(user_id, conversation_id, level)


async def _stream_import(
    store: FakeConversationStore, permissions: FakePermissionStore, sid: str
) -> list[dict[str, Any]]:
    pair = TunnelPair()
    # The host belongs to "local", who is importing.
    app = imports_app(
        store,
        host_registry=pair.registry,
        host=host_record(),
        permission_store=permissions,
        user_id="local",
    )
    with patch_local_sessions({sid: local_session(sid)}):
        async with pair:
            async with client(app) as http:
                response = await http.post(
                    "/v1/imports/local/stream",
                    json={"host_id": HOST_ID, "source": "all", "limit": 10},
                )
    return ndjson(response)


class StoreAssignedIdTest(ImportPatchTestCase):
    """A store that assigns its own conversation id: the import must follow it."""

    def _assert_written_under(
        self,
        store: _StoreAssignedIdStore,
        permissions: FakePermissionStore,
        user_id: str,
        external_id: str,
        session_id: str,
    ) -> None:
        assert store.writes == [
            ("append", session_id),
            ("set_labels", session_id),
            ("set_external_session_id", session_id),
        ]
        assert permissions.grants == {(user_id, session_id): imports_module.LEVEL_OWNER}
        assert store.find_conversation_by_external_session_id(external_id).id == session_id
        assert len(store.items[session_id]) == 1

    def test_cli_import_writes_under_the_store_assigned_id(self) -> None:
        store, permissions = _StoreAssignedIdStore(), _Int64IdPermissions()
        response = asyncio.run(_post_cli(store, permissions=permissions, user_id="alice"))
        assert response.status_code == 201, response.text
        assert store.requested == [_CID]
        (session_id,) = store.conversations
        assert session_id != _CID
        assert response.json()["session_id"] == session_id
        self._assert_written_under(store, permissions, "alice", _EXT, session_id)

    def test_stream_import_writes_under_the_store_assigned_id(self) -> None:
        store, permissions = _StoreAssignedIdStore(), _Int64IdPermissions()
        events = asyncio.run(_stream_import(store, permissions, "s0"))
        (session_id,) = store.conversations
        assert [e["session_id"] for e in events if e["event"] == "session"] == [session_id]
        done = events[-1]
        assert (done["imported"], done["already_imported"], done["failed"]) == (1, 0, 0)
        self._assert_written_under(store, permissions, "local", "s0", session_id)

    def test_reimport_names_the_store_assigned_id(self) -> None:
        store, permissions = _StoreAssignedIdStore(), _Int64IdPermissions()
        first = asyncio.run(_post_cli(store, permissions=permissions, user_id="alice"))
        session_id = first.json()["session_id"]
        again = asyncio.run(_post_cli(store, permissions=permissions, user_id="alice"))
        assert again.status_code == 409, again.text
        error = again.json()["error"]
        assert (error["import_code"], error["session_id"]) == ("already_imported", session_id)
        assert error["message"] == f"This claude session already exists as {session_id}"
        assert list(store.conversations) == [session_id]

    def test_stream_reimport_is_already_imported(self) -> None:
        store, permissions = _StoreAssignedIdStore(), _Int64IdPermissions()
        asyncio.run(_stream_import(store, permissions, "s0"))
        events = asyncio.run(_stream_import(store, permissions, "s0"))
        done = events[-1]
        assert (done["imported"], done["already_imported"], done["failed"]) == (0, 1, 0)
        assert [e for e in events if e["event"] == "session"] == []
        assert len(store.requested) == 1

    def test_failure_after_create_rolls_back_the_store_assigned_id(self) -> None:
        store, permissions = _StoreAssignedIdStore(), _Int64IdPermissions()

        def fail(_conversation_id: str, _value: str) -> None:
            raise RuntimeError("storage unavailable")

        store.on_set_external = fail
        response = asyncio.run(_post_cli(store, permissions=permissions, user_id="alice"))
        assert response.status_code == 500, response.text
        assert response.json()["error"]["import_code"] == "internal"
        (granted,) = {cid for _user, cid in permissions.grants}
        assert store.deleted == [granted]
        assert store.conversations == {}

        store.on_set_external = None
        again = asyncio.run(_post_cli(store, permissions=permissions, user_id="alice"))
        assert again.status_code == 201, again.text

    def test_cancelled_import_rolls_back_the_store_assigned_id(self) -> None:
        async def scenario() -> None:
            store = _StoreAssignedIdStore()
            entered = threading.Event()
            release = threading.Event()

            def slow_append(_conversation_id: str, _items: list[Any]) -> None:
                entered.set()
                release.wait(timeout=10)

            store.on_append = slow_append
            request = asyncio.create_task(_post_cli(store))
            await _wait_until(entered.is_set)
            request.cancel()
            try:  # noqa: SIM105
                await request
            except asyncio.CancelledError:
                pass
            (session_id,) = store.conversations
            release.set()
            await _wait_until(lambda: store.deleted == [session_id])
            assert store.conversations == {}

        asyncio.run(scenario())


class _AliasingStore(FakeConversationStore):
    """Keeps the requested id unique but stores the row under an id of its own."""

    def __init__(self) -> None:
        super().__init__()
        self.aliases: dict[str, str] = {}

    def create_conversation(self, **kwargs: Any) -> Any:
        requested = kwargs["conversation_id"]
        if requested in self.aliases:
            raise ConversationAlreadyExistsError(requested)
        assigned = f"node-{len(self.aliases) + 1}"
        self.aliases[requested] = assigned
        return super().create_conversation(**{**kwargs, "conversation_id": assigned})

    def get_conversation(self, conversation_id: str) -> Any:
        return super().get_conversation(self.aliases.get(conversation_id, conversation_id))


class ConflictNamesTheExistingRowTest(ImportPatchTestCase):
    def test_conflict_on_the_requested_id_names_the_existing_row(self) -> None:
        # An import still writing (young, no external id yet) holds the
        # requested id; the 409 points at the row the store actually holds.
        store = _AliasingStore()
        store.create_conversation(conversation_id=_CID, title="in flight")
        response = asyncio.run(_post_cli(store))
        assert response.status_code == 409, response.text
        error = response.json()["error"]
        assert (error["import_code"], error["session_id"]) == ("already_imported", "node-1")


if __name__ == "__main__":
    unittest.main()
