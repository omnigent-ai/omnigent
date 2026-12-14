"""What an import leaves in the store when it fails, is cancelled, or is cut off.

Every scenario runs on the real SQLite stores. The external session id, the
dedupe key, is written last, so a row without it is an import that never finished:

- an exception or a cancelled request removes the row under the source lock,
  so a retry of the same session waits for the cleanup;
- a write the server itself cancelled (shutdown) is left alone, because its
  worker thread may still be writing;
- a row a crash or shutdown left is not counted as imported: importing it
  again is a conflict that names ``--force``, which replaces it.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from omnigent.db.utils import builtin_agent_id
from omnigent.entities import MessageData, NewConversationItem
from omnigent.errors import OmnigentError
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.routes import imports as imports_module
from omnigent.server.routes.imports import _import_conversation_id, create_imports_router
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import sqlalchemy_store as conversation_sqlalchemy
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

_HOST = "host_0123456789abcdef0123456789abcdef"


def _seed_claude_agent(db_uri: str) -> str:
    """Seed the built-in agent because focused app tests skip lifespan startup."""
    agent_id = builtin_agent_id("claude-native-ui")
    SqlAlchemyAgentStore(db_uri).create(
        agent_id, name="claude-native-ui", bundle_location="builtin://claude-native-ui"
    )
    return agent_id


def _item(text: str, response_id: str = "claude:1") -> dict[str, Any]:
    return {
        "type": "message",
        "response_id": response_id,
        "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
    }


def _stored_item(text: str) -> NewConversationItem:
    return NewConversationItem(
        type="message",
        response_id="claude:old",
        data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
    )


def _body(external_session_id: str, *texts: str, force: bool = False) -> dict[str, Any]:
    return {
        "source": "claude",
        "external_session_id": external_session_id,
        "workspace": "/repo",
        "force": force,
        "items": [_item(text, f"claude:{i}") for i, text in enumerate(texts or ("hi",))],
    }


def _texts(store: SqlAlchemyConversationStore, conversation_id: str) -> list[str]:
    return [
        item.data.content[0]["text"]  # type: ignore[union-attr]
        for item in store.list_items(conversation_id, limit=100).data
    ]


def _app(
    db_uri: str,
    *,
    conversation_store: SqlAlchemyConversationStore | None = None,
    user_id: Callable[[Request], str | None] | None = None,
    sessions: list[dict[str, Any]] | None = None,
    monkeypatch: pytest.MonkeyPatch | None = None,
) -> FastAPI:
    """The imports router on real stores, with auth when ``user_id`` is given.

    ``sessions`` replaces the host stream, so ``/v1/imports/local`` saves them.
    """
    _seed_claude_agent(db_uri)
    if sessions is not None:
        assert monkeypatch is not None

        async def _host_stream(**_kwargs: object):
            for session in sessions:
                yield session

        monkeypatch.setattr(imports_module, "_stream_local_sessions_from_host", _host_stream)
    host_conn = SimpleNamespace(host_id=_HOST, pending_import_local={})
    router = create_imports_router(
        conversation_store or SqlAlchemyConversationStore(db_uri),
        SqlAlchemyAgentStore(db_uri),
        auth_provider=SimpleNamespace(get_user_id=user_id) if user_id else None,  # type: ignore[arg-type]
        permission_store=SqlAlchemyPermissionStore(db_uri) if user_id else None,
        host_registry=SimpleNamespace(get=lambda _host_id: host_conn),  # type: ignore[arg-type]
        host_store=SimpleNamespace(  # type: ignore[arg-type]
            get_host=lambda _host_id: SimpleNamespace(user_id=None, host_id=_HOST, name="laptop")
        ),
    )
    app = FastAPI()
    app.include_router(router, prefix="/v1")

    @app.exception_handler(OmnigentError)
    async def _handle(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    return app


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _host_session(external_session_id: str, *texts: str) -> dict[str, Any]:
    return {
        "external_session_id": external_session_id,
        "workspace": "/repo",
        "items": [_item(text, f"claude:{i}") for i, text in enumerate(texts or ("hi",))],
        "title": external_session_id,
        "source": "claude",
    }


async def _local_import(app: FastAPI) -> dict[str, Any]:
    async with _client(app) as http:
        response = await http.post(
            "/v1/imports/local", json={"host_id": _HOST, "source": "claude", "limit": 5}
        )
    assert response.status_code == 200, response.text
    return response.json()


class _Gate:
    """Parks the first call of a real store method in its worker thread until released."""

    def __init__(self, cls: type, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        original = getattr(cls, name)
        calls: list[object] = []

        def gated(store: object, *args: object, **kwargs: object) -> object:
            calls.append(args)
            if len(calls) > 1:
                return original(store, *args, **kwargs)
            self.entered.set()
            assert self.release.wait(10)
            try:
                return original(store, *args, **kwargs)
            finally:
                self.finished.set()

        monkeypatch.setattr(cls, name, gated)

    async def wait_entered(self) -> None:
        assert await asyncio.to_thread(self.entered.wait, 10)


async def _cancel(task: asyncio.Future[Any], *, then: Callable[[], None]) -> None:
    """Cancel a request, run ``then`` (release its worker), and see it end cancelled."""
    task.cancel()
    then()
    with pytest.raises(asyncio.CancelledError):
        await task


def _write_task() -> asyncio.Task[Any]:
    """The task running ``_persist_import``'s write, as a shutdown would find it."""
    (task,) = [
        task
        for task in asyncio.all_tasks()
        if task.get_coro().__qualname__.endswith("_persist_import.<locals>._write")  # type: ignore[union-attr]
    ]
    return task


# ── 2. A cancelled request leaves nothing, and a retry waits for its cleanup ────


async def test_cancel_mid_write_leaves_nothing_and_a_retry_waits_for_the_cleanup(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _Gate(SqlAlchemyConversationStore, "append", monkeypatch)
    app = _app(db_uri)
    async with _client(app) as http:
        first = asyncio.ensure_future(http.post("/v1/imports", json=_body("ext-cancel", "a")))
        await gate.wait_entered()
        retry = asyncio.ensure_future(http.post("/v1/imports", json=_body("ext-cancel", "b")))
        first.cancel()
        await asyncio.sleep(0.2)
        # The cancelled attempt still holds the source lock: its write is running.
        assert not retry.done()
        gate.release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        response = await retry
    assert response.status_code == 201, response.text
    store = SqlAlchemyConversationStore(db_uri)
    kept = store.find_conversation_by_external_session_id("ext-cancel")
    assert kept is not None and kept.id == response.json()["session_id"]
    # Only the retry's items: the cancelled attempt's row was removed before it ran.
    assert _texts(store, kept.id) == ["b"]


async def test_cancelled_host_save_leaves_nothing_and_a_retry_waits_for_the_cleanup(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _Gate(SqlAlchemyConversationStore, "append", monkeypatch)
    app = _app(db_uri, sessions=[_host_session("ext-host", "a")], monkeypatch=monkeypatch)
    async with _client(app) as http:
        first = asyncio.ensure_future(
            http.post("/v1/imports/local", json={"host_id": _HOST, "source": "claude"})
        )
        await gate.wait_entered()
        retry = asyncio.ensure_future(http.post("/v1/imports", json=_body("ext-host", "b")))
        first.cancel()
        await asyncio.sleep(0.2)
        # The host save holds the same source lock as /v1/imports until it is cleaned up.
        assert not retry.done()
        gate.release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        response = await retry
    assert response.status_code == 201, response.text
    store = SqlAlchemyConversationStore(db_uri)
    kept = store.find_conversation_by_external_session_id("ext-host")
    assert kept is not None and kept.id == response.json()["session_id"]
    assert _texts(store, kept.id) == ["b"]


# ── 3. Cancelled after the commit ────────────────────────────────────────────────


async def test_import_cancelled_after_its_commit_is_still_undone(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _Gate(SqlAlchemyConversationStore, "set_external_session_id", monkeypatch)
    app = _app(db_uri)
    async with _client(app) as http:
        task = asyncio.ensure_future(http.post("/v1/imports", json=_body("ext-late", "a")))
        await gate.wait_entered()
        await _cancel(task, then=gate.release.set)
    store = SqlAlchemyConversationStore(db_uri)
    assert store.find_conversation_by_external_session_id("ext-late") is None
    assert store.get_conversation(_import_conversation_id("claude", "ext-late")) is None


async def test_forced_replacement_committed_before_cancellation_is_kept(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its original is already gone, so the committed replacement is what remains."""
    app = _app(db_uri)
    async with _client(app) as http:
        created = await http.post("/v1/imports", json=_body("ext-force", "old"))
        assert created.status_code == 201, created.text
        gate = _Gate(SqlAlchemyConversationStore, "set_external_session_id", monkeypatch)
        task = asyncio.ensure_future(
            http.post("/v1/imports", json=_body("ext-force", "new", force=True))
        )
        await gate.wait_entered()
        await _cancel(task, then=gate.release.set)
    store = SqlAlchemyConversationStore(db_uri)
    kept = store.find_conversation_by_external_session_id("ext-force")
    assert kept is not None and kept.id == created.json()["session_id"]
    assert _texts(store, kept.id) == ["new"]


# ── 4. A replacement of a native run, cancelled ─────────────────────────────────


async def test_cancelled_replacement_of_a_native_session_keeps_the_native_row(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    native = store.create_conversation(agent_id=builtin_agent_id("claude-native-ui"), title="n")
    store.set_external_session_id(native.id, "ext-native")
    gate = _Gate(SqlAlchemyConversationStore, "append", monkeypatch)
    async with _client(app) as http:
        task = asyncio.ensure_future(
            http.post("/v1/imports", json=_body("ext-native", "new", force=True))
        )
        await gate.wait_entered()
        await _cancel(task, then=gate.release.set)
    found = store.find_conversation_by_external_session_id("ext-native")
    assert found is not None and found.id == native.id
    assert store.get_conversation(_import_conversation_id("claude", "ext-native")) is None


# ── 5. Shutdown cancels the write itself: the row is left alone ─────────────────


@pytest.mark.parametrize("user", [None, "bob@example.com"], ids=["auth-off", "auth-on"])
async def test_write_cancelled_by_shutdown_is_left_until_its_importer_forces_it(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, user: str | None
) -> None:
    gate = _Gate(SqlAlchemyConversationStore, "append", monkeypatch)
    app = _app(db_uri, user_id=(lambda _request: user) if user is not None else None)
    conversation_id = _import_conversation_id("claude", "ext-shutdown")
    async with _client(app) as http:
        task = asyncio.ensure_future(http.post("/v1/imports", json=_body("ext-shutdown", "a")))
        await gate.wait_entered()
        # Shutdown cancels every task, the write as well as the request.
        _write_task().cancel()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Nothing was deleted while the worker thread was still writing.
        store = SqlAlchemyConversationStore(db_uri)
        assert store.get_conversation(conversation_id) is not None
        gate.release.set()
        assert await asyncio.to_thread(gate.finished.wait, 10)
        left = store.get_conversation(conversation_id)
        assert left is not None and left.external_session_id is None
        assert _texts(store, conversation_id) == ["a"]  # no item without its conversation

        again = await http.post("/v1/imports", json=_body("ext-shutdown", "b"))
        # Not repaired: the next import is the conflict for a row that never finished.
        assert again.status_code == 409, again.text
        assert "did not finish" in again.json()["error"]["message"]
        assert _texts(store, conversation_id) == ["a"]
        # The importer already owns the row, so --force replaces it even with auth on.
        forced = await http.post("/v1/imports", json=_body("ext-shutdown", "b", force=True))
    assert forced.status_code == 201, forced.text
    assert forced.json()["session_id"] == conversation_id
    assert _texts(SqlAlchemyConversationStore(db_uri), conversation_id) == ["b"]
    if user is not None:
        assert SqlAlchemyPermissionStore(db_uri).check_access(user, conversation_id, LEVEL_OWNER)


# ── 6. A row a crash left is a conflict until --force replaces it ──────────────


def _no_external_id(store: SqlAlchemyConversationStore, external: str) -> None:
    row = store.create_conversation(
        agent_id=builtin_agent_id("claude-native-ui"),
        title="partial",
        conversation_id=_import_conversation_id("claude", external),
    )
    store.append(row.id, [_stored_item("partial")])


def _row_without_metadata(store: SqlAlchemyConversationStore, external: str) -> None:
    # A crash between create_conversation's two transactions.
    real = conversation_sqlalchemy.run_write_transaction

    def crash_on_metadata(sessionmaker: Any, name: str, write: Any) -> Any:
        if name == "insert_conversation_metadata":
            raise RuntimeError("process died")
        return real(sessionmaker, name, write)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(conversation_sqlalchemy, "run_write_transaction", crash_on_metadata)
        with pytest.raises(RuntimeError):
            store.create_conversation(
                agent_id=builtin_agent_id("claude-native-ui"),
                title="partial",
                conversation_id=_import_conversation_id("claude", external),
            )


_CRASH_SHAPES: dict[str, Callable[[SqlAlchemyConversationStore, str], None]] = {
    "no-external-id": _no_external_id,
    "row-without-metadata": _row_without_metadata,
}


@pytest.mark.parametrize("shape", list(_CRASH_SHAPES))
async def test_a_half_written_row_is_a_conflict_until_forced(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    external = f"ext-crash-{shape}"
    conversation_id = _import_conversation_id("claude", external)
    app = _app(db_uri, sessions=[_host_session(external, "fresh")], monkeypatch=monkeypatch)
    store = SqlAlchemyConversationStore(db_uri)
    _CRASH_SHAPES[shape](store, external)
    left = _texts(store, conversation_id)
    hint = f"import --harness claude --session {external} --force"

    # Not counted as imported: the host path reports it with the command that replaces it.
    tally = await _local_import(app)
    assert (tally["imported"], tally["already_imported"], tally["failed"]) == (0, 0, 1)
    (failure,) = tally["failures"]
    assert failure["external_session_id"] == external
    assert "did not finish" in failure["reason"] and hint in failure["reason"]
    async with _client(app) as http:
        plain = await http.post("/v1/imports", json=_body(external, "fresh"))
        assert plain.status_code == 409, plain.text
        assert plain.json()["error"] == {"code": "conflict", "message": failure["reason"]}
        assert _texts(store, conversation_id) == left
        assert store.find_conversation_by_external_session_id(external) is None
        forced = await http.post("/v1/imports", json=_body(external, "fresh", force=True))
    assert forced.status_code == 201, forced.text
    assert forced.json()["session_id"] == conversation_id
    replaced = store.find_conversation_by_external_session_id(external)
    assert replaced is not None and replaced.id == conversation_id
    assert _texts(store, conversation_id) == ["fresh"]


async def test_another_users_half_written_row_is_neither_disclosed_nor_replaced(
    db_uri: str,
) -> None:
    app = _app(db_uri, user_id=lambda _request: "bob@example.com")
    store = SqlAlchemyConversationStore(db_uri)
    _no_external_id(store, "ext-alice")
    conversation_id = _import_conversation_id("claude", "ext-alice")
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("alice@example.com")
    permissions.grant("alice@example.com", conversation_id, LEVEL_OWNER)
    async with _client(app) as http:
        plain = await http.post("/v1/imports", json=_body("ext-alice", "bob's"))
        forced = await http.post("/v1/imports", json=_body("ext-alice", "bob's", force=True))
    assert (plain.status_code, forced.status_code) == (404, 404), (plain.text, forced.text)
    assert _texts(store, conversation_id) == ["partial"]


# ── 7. An exception mid-write rolls back, under any store's ids ────────────────


class _StoreAssignedIds(SqlAlchemyConversationStore):
    """A store that allocates its own conversation ids, which the ABC allows.

    Pins that every write after the create targets the returned id.
    """

    def create_conversation(self, **kwargs: Any) -> Any:  # type: ignore[override]
        kwargs.pop("conversation_id", None)
        return super().create_conversation(**kwargs)


@pytest.mark.parametrize("store_ids", [False, True], ids=["deterministic", "store-assigned"])
async def test_an_exception_mid_write_rolls_the_row_back(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, store_ids: bool
) -> None:
    store = _StoreAssignedIds(db_uri) if store_ids else SqlAlchemyConversationStore(db_uri)
    app = _app(db_uri, conversation_store=store)
    created: list[str] = []
    real_create = type(store).create_conversation

    def recording_create(self: SqlAlchemyConversationStore, **kwargs: Any) -> Any:
        row = real_create(self, **kwargs)
        created.append(row.id)
        return row

    def failing_labels(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("storage backend went away")

    monkeypatch.setattr(type(store), "create_conversation", recording_create)
    monkeypatch.setattr(SqlAlchemyConversationStore, "set_labels", failing_labels)
    # The storage error itself is the server's 500 to answer.
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        response = await http.post("/v1/imports", json=_body("ext-boom", "a"))
    assert response.status_code == 500, response.text
    (row_id,) = created
    assert store.get_conversation(row_id) is None


@pytest.mark.parametrize("fault", ["cancelled", "exception"])
async def test_an_undone_import_leaves_no_owner_grant(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """The owner grant is written before the items, and the rollback removes it too."""
    app = _app(db_uri, user_id=lambda _request: "bob@example.com")
    conversation_id = _import_conversation_id("claude", "ext-undone")
    permissions = SqlAlchemyPermissionStore(db_uri)
    gate = _Gate(SqlAlchemyConversationStore, "append", monkeypatch)
    if fault == "exception":

        def failing_labels(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("storage backend went away")

        monkeypatch.setattr(SqlAlchemyConversationStore, "set_labels", failing_labels)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        task = asyncio.ensure_future(http.post("/v1/imports", json=_body("ext-undone", "a")))
        await gate.wait_entered()
        assert permissions.check_access("bob@example.com", conversation_id, LEVEL_OWNER)
        if fault == "cancelled":
            await _cancel(task, then=gate.release.set)
        else:
            gate.release.set()
            assert (await task).status_code == 500
    assert SqlAlchemyConversationStore(db_uri).get_conversation(conversation_id) is None
    assert not permissions.has_any_grants(conversation_id)


async def test_cancelled_import_rolls_back_the_store_assigned_id(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _StoreAssignedIds(db_uri)
    gate = _Gate(SqlAlchemyConversationStore, "append", monkeypatch)
    app = _app(db_uri, conversation_store=store)
    async with _client(app) as http:
        task = asyncio.ensure_future(http.post("/v1/imports", json=_body("ext-assigned", "a")))
        await gate.wait_entered()
        await _cancel(task, then=gate.release.set)
        again = await http.post("/v1/imports", json=_body("ext-assigned", "b"))
    assert again.status_code == 201, again.text
    assert again.json()["session_id"] != _import_conversation_id("claude", "ext-assigned")
    kept = store.find_conversation_by_external_session_id("ext-assigned")
    assert kept is not None and _texts(store, kept.id) == ["b"]
