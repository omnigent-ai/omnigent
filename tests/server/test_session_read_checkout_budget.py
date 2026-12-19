"""Pool-checkout budget of the reads the web app issues when a session is opened.

Opening a session page fires the session snapshot and the sidebar list. Each
handler runs several store calls back to back; every call that checks out its
own pooled connection costs a checkout and, on Postgres, a ``pool_pre_ping``
round trip. One request should hold one connection per engine.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, event

from omnigent._wrapper_labels import CODEX_NATIVE_WRAPPER_VALUE, WRAPPER_LABEL_KEY
from omnigent.db.utils import get_or_create_engine
from omnigent.server.auth import LEVEL_READ
from omnigent.server.session_pull_requests import PullRequestRefresher
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.session_journal_store import SessionJournalStore
from tests._helpers.session import post_session_bundle
from tests._helpers.statements import recorded_statements
from tests.server.helpers import build_agent_bundle

OWNER = {"X-Forwarded-Email": "owner@example.test"}
ADMIN = {"X-Forwarded-Email": "admin@example.test"}
# Query strings the web chat surface sends on session open (captured from the SPA).
SNAPSHOT_QUERY = (
    "include_items=false&include_liveness=false&include_usage=false&refresh_state=true"
)
SIDEBAR_QUERY = "order=desc&sort_by=updated_at&limit=30&visibility=mine"


class CheckoutMeter:
    """Pool checkouts and dialect pre-pings observed on one engine."""

    def __init__(self) -> None:
        self.checkouts = 0
        self.pings = 0


@contextmanager
def meter_engine(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[CheckoutMeter]:
    meter = CheckoutMeter()

    def _on_checkout(_dbapi: object, _record: object, _proxy: object) -> None:
        meter.checkouts += 1

    original_ping = engine.dialect.do_ping

    def _do_ping(dbapi_connection: object) -> bool:
        meter.pings += 1
        return original_ping(dbapi_connection)

    event.listen(engine, "checkout", _on_checkout)
    monkeypatch.setattr(engine.dialect, "do_ping", _do_ping)
    try:
        yield meter
    finally:
        event.remove(engine, "checkout", _on_checkout)


@contextmanager
def thread_hops(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Names of the functions sent to a worker thread with ``asyncio.to_thread``."""
    hops: list[str] = []
    to_thread = asyncio.to_thread

    async def _to_thread(func: Any, /, *args: Any, **kwargs: Any) -> Any:
        hops.append(getattr(func, "__qualname__", repr(func)))
        return await to_thread(func, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(asyncio, "to_thread", _to_thread)
        yield hops


async def _create_session(client: httpx.AsyncClient, title: str | None = None) -> str:
    response = await post_session_bundle(
        client.post,
        "/v1/sessions",
        build_agent_bundle(name="hello_world"),
        metadata={"title": title} if title else None,
        headers=OWNER,
    )
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


def _skip_background_pull_request_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the list's background PR refresh task out of the metered window.

    Listing an unsynced session schedules a separate refresh task with its own
    reads; it is not part of the request's read burst, but it can race into
    the meter.
    """
    monkeypatch.setattr(PullRequestRefresher, "request", lambda _self, _session_id: None)


def _assert_one_checkout(meter: CheckoutMeter, request: str) -> None:
    assert meter.checkouts >= 1, (
        f"{request}: meter saw no checkouts; attached to the wrong engine?"
    )
    assert meter.checkouts == 1, (
        f"{request} must reuse one pooled connection, took {meter.checkouts} checkouts "
        f"({meter.pings} pre-ping round trips)"
    )
    assert meter.pings <= 1, f"{request} paid {meter.pings} pre-ping round trips for one request"


@pytest.mark.asyncio
async def test_session_snapshot_read_costs_one_checkout(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await _create_session(auth_client)
    request = f"/v1/sessions/{session_id}?{SNAPSHOT_QUERY}"

    with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
        response = await auth_client.get(request, headers=OWNER)

    assert response.status_code == 200, response.text
    assert response.json()["id"] == session_id
    _assert_one_checkout(meter, f"GET {request}")


@pytest.mark.asyncio
async def test_session_snapshot_read_costs_one_checkout_for_admin(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An admin's access check skips the conversation read, so the snapshot reads it."""
    session_id = await _create_session(auth_client)
    SqlAlchemyPermissionStore(db_uri).ensure_user(ADMIN["X-Forwarded-Email"], is_admin=True)
    request = f"/v1/sessions/{session_id}?{SNAPSHOT_QUERY}"

    with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
        response = await auth_client.get(request, headers=ADMIN)

    assert response.status_code == 200, response.text
    assert response.json()["id"] == session_id
    _assert_one_checkout(meter, f"GET {request}")


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", [OWNER, ADMIN], ids=["owner", "admin"])
async def test_session_items_read_costs_one_checkout(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caller: dict[str, str],
) -> None:
    """The access check and transcript page share a checkout and need no session labels."""
    session_id = await _create_session(auth_client)
    SqlAlchemyConversationStore(db_uri).set_labels(session_id, {"topic": "review"})
    SqlAlchemyPermissionStore(db_uri).ensure_user(ADMIN["X-Forwarded-Email"], is_admin=True)
    request = f"/v1/sessions/{session_id}/items?limit=100&order=desc"

    with (
        meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter,
        recorded_statements(db_uri, own_work_only=True) as statements,
    ):
        response = await auth_client.get(request, headers=caller)

    assert response.status_code == 200, response.text
    assert response.json()["object"] == "list"
    _assert_one_checkout(meter, f"GET {request}")
    assert any("conversation_items" in sql for sql in statements)
    assert not any("conversation_labels" in sql for sql in statements)


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["limit=20", "descendants=true"])
async def test_child_sessions_read_costs_one_checkout(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    """The access check, the parent row and the listing share one worker hop."""
    session_id = await _create_session(auth_client)
    request = f"/v1/sessions/{session_id}/child_sessions?{query}"

    with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
        response = await auth_client.get(request, headers=OWNER)

    assert response.status_code == 200, response.text
    assert response.json()["data"] == []
    _assert_one_checkout(meter, f"GET {request}")


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", [OWNER, ADMIN], ids=["owner", "admin"])
async def test_codex_goal_session_read_costs_one_checkout(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caller: dict[str, str],
) -> None:
    """A goal read's live access check and its session row share one checkout."""
    from omnigent.server.routes.codex.sessions import _read_codex_native_goal_session

    session_id = await _create_session(auth_client)
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_labels(session_id, {WRAPPER_LABEL_KEY: CODEX_NATIVE_WRAPPER_VALUE})
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(ADMIN["X-Forwarded-Email"], is_admin=True)

    with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
        conv = _read_codex_native_goal_session(
            caller["X-Forwarded-Email"], session_id, LEVEL_READ, permissions, conversations
        )

    assert conv.id == session_id
    _assert_one_checkout(meter, "the access check and session read of GET codex_goal")


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", [OWNER, ADMIN], ids=["owner", "admin"])
async def test_session_journal_read_costs_one_checkout(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caller: dict[str, str],
) -> None:
    """The access check, the session row and the journal page share one worker hop."""
    session_id = await _create_session(auth_client)
    SqlAlchemyPermissionStore(db_uri).ensure_user(ADMIN["X-Forwarded-Email"], is_admin=True)
    SessionJournalStore(db_uri).append(
        session_id, "note", {"body": "profile first"}, idempotency_key="note:1"
    )
    request = f"/v1/sessions/{session_id}/journal"

    with (
        meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter,
        recorded_statements(db_uri, own_work_only=True) as statements,
        thread_hops(monkeypatch) as hops,
    ):
        response = await auth_client.get(request, headers=caller)

    assert response.status_code == 200, response.text
    assert [entry["content"] for entry in response.json()["data"]] == [{"body": "profile first"}]
    assert any("session_journal_entries" in sql for sql in statements)
    assert not any("conversation_labels" in sql for sql in statements)
    _assert_one_checkout(meter, f"GET {request}")
    assert len(hops) == 1, f"GET {request} hopped to a worker thread for each of {hops}"


@pytest.mark.asyncio
async def test_session_sidebar_list_costs_one_checkout(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await _create_session(auth_client)
    _skip_background_pull_request_refresh(monkeypatch)
    request = f"/v1/sessions?{SIDEBAR_QUERY}"

    with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
        response = await auth_client.get(request, headers=OWNER)

    assert response.status_code == 200, response.text
    assert [row["id"] for row in response.json()["data"]] == [session_id]
    _assert_one_checkout(meter, f"GET {request}")


@pytest.mark.asyncio
async def test_session_sidebar_search_costs_one_checkout(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sidebar search shares the checkout too, including the Postgres statement timeout."""
    session_id = await _create_session(auth_client, title="budget search target")
    await _create_session(auth_client, title="unrelated")
    _skip_background_pull_request_refresh(monkeypatch)
    request = f"/v1/sessions?{SIDEBAR_QUERY}&search_query=budget"

    with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
        response = await auth_client.get(request, headers=OWNER)

    assert response.status_code == 200, response.text
    assert [row["id"] for row in response.json()["data"]] == [session_id]
    _assert_one_checkout(meter, f"GET {request}")


@pytest.mark.asyncio
async def test_session_sidebar_list_costs_one_checkout_across_batches(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every per-batch read shares the request's one checkout and one worker hop."""
    from omnigent.server.routes.sessions import routes_core

    first_id = await _create_session(auth_client)
    second_id = await _create_session(auth_client)
    _skip_background_pull_request_refresh(monkeypatch)
    monkeypatch.setattr(routes_core, "_SESSION_LIST_BATCH_SIZE", 1)
    request = f"/v1/sessions?{SIDEBAR_QUERY}"

    with (
        meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter,
        thread_hops(monkeypatch) as hops,
    ):
        response = await auth_client.get(request, headers=OWNER)

    assert response.status_code == 200, response.text
    rows = {row["id"]: row for row in response.json()["data"]}
    assert set(rows) == {first_id, second_id}
    assert {row["agent_name"] for row in rows.values()} == {"hello_world"}
    _assert_one_checkout(meter, f"GET {request} in one-row batches")
    assert len(hops) == 1, f"GET {request} hopped to a worker thread for each of {hops}"


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", [OWNER, ADMIN], ids=["owner", "admin"])
async def test_session_pull_requests_read_costs_one_checkout(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caller: dict[str, str],
) -> None:
    from omnigent.stores.session_pull_request_store import SessionPullRequestStore

    session_id = await _create_session(auth_client)
    SqlAlchemyPermissionStore(db_uri).ensure_user(ADMIN["X-Forwarded-Email"], is_admin=True)
    SessionPullRequestStore(db_uri).apply_report(session_id, [], complete=True)
    request = f"/v1/sessions/{session_id}/pull-requests"
    with (
        meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter,
        thread_hops(monkeypatch) as hops,
    ):
        response = await auth_client.get(request, headers=caller)

    assert response.status_code == 200, response.text
    assert response.json()["synced"] is True
    assert response.json()["data"] == []
    _assert_one_checkout(meter, f"GET {request}")
    assert len(hops) == 1, hops
