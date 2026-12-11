"""Guards the reconnect catch-up request budget, response cap and fixed statement count."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

import omnigent.runner.app as runner_app_module
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import MessageData, NewConversationItem
from omnigent.runner import create_runner_app
from omnigent.runner._entry import _on_tunnel_reconnect
from omnigent.runner.identity import (
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.stores.conversation_store import ConversationStore
from tests._helpers.statements import recorded_statements
from tests.server.test_runner_query_budget import budget_app as budget_app

pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("features", [""])]

_TOKEN = "catch-up-budget-token"
_RUNNER = token_bound_runner_id(_TOKEN)
_CATCH_UP_PATH = "/v1/session-items/catch-up"
_SESSION_COUNT = 300
_CHANGED_INDEXES = (7, 150, 299)
# ceil(300 / 33): the server takes at most 33 sessions per catch-up request.
_BATCHES = 10


def _message(text: str) -> NewConversationItem:
    return NewConversationItem(
        type="message",
        response_id="resp_catch_up_budget",
        data=MessageData(
            role="assistant", content=[{"type": "output_text", "text": text}], agent="worker"
        ),
    )


def _seed_sessions(store: ConversationStore, count: int, texts: int) -> list[str]:
    session_ids = []
    for index in range(count):
        conversation = store.create_conversation(runner_id=_RUNNER)
        store.append(conversation.id, [_message(f"seed-{index}-{text}") for text in range(texts)])
        session_ids.append(conversation.id)
    return session_ids


@contextmanager
def _isolated_histories() -> Iterator[dict[str, list]]:
    # Other tests leave sessions in the module-level history ref; set them aside for a run.
    histories = runner_app_module._session_histories_ref
    leftover = dict(histories)
    histories.clear()
    try:
        yield histories
    finally:
        histories.clear()
        histories.update(leftover)


@dataclass
class _Wire:
    # Every request the runner sent to the server, as (method, path).
    requests: list[tuple[str, str]] = field(default_factory=list)
    # Items carried by each catch-up batch response, in order.
    batch_item_counts: list[int] = field(default_factory=list)
    # Catch-up POSTs sent so far, counting from 1 on each read.
    posts: int = 0


@asynccontextmanager
async def _runner_on(
    app: FastAPI,
    on_post: Callable[[_Wire], Awaitable[None]] | None = None,
    token: str = _TOKEN,
) -> AsyncIterator[tuple[FastAPI, _Wire]]:
    wire = _Wire()

    async def record_request(request: httpx.Request) -> None:
        wire.requests.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == _CATCH_UP_PATH:
            wire.posts += 1
            if on_post is not None:
                await on_post(wire)

    async def record_response(response: httpx.Response) -> None:
        if response.request.method == "POST" and response.request.url.path == _CATCH_UP_PATH:
            await response.aread()
            body = response.json()
            wire.batch_item_counts.append(
                sum(len(entry["data"]) for entry in body.get("sessions", []))
            )

    server_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://server",
        headers={RUNNER_TUNNEL_TOKEN_HEADER: token},
        event_hooks={"request": [record_request], "response": [record_response]},
    )
    runner_app = create_runner_app(server_client=server_client)
    try:
        async with runner_app.router.lifespan_context(runner_app):
            yield runner_app, wire
    finally:
        await server_client.aclose()


async def _seed_history_and_cursors(runner_app: FastAPI, histories: dict, session_ids: list[str]):
    # Session init needs a harness process manager, so the runner's session registry is seeded
    # directly. One catch-up pass then loads each history and sets its cursor.
    for session_id in session_ids:
        histories[session_id] = []
    await runner_app.state.catch_up_scan()


def _texts_in_order(history: list, pattern: str) -> list[int]:
    return [int(match) for match in re.findall(pattern, json.dumps(history))]


async def test_reconnect_catch_up_stays_within_a_fixed_request_budget(
    budget_app: FastAPI,
) -> None:
    store = budget_app.state.runner_router._conversation_store
    session_ids = _seed_sessions(store, _SESSION_COUNT, 2)
    with _isolated_histories() as histories:
        async with _runner_on(budget_app) as (runner_app, wire):
            await _seed_history_and_cursors(runner_app, histories, session_ids)
            assert all(len(histories[session_id]) == 2 for session_id in session_ids)

            changed = [session_ids[index] for index in _CHANGED_INDEXES]
            for session_id in changed:
                store.append(
                    session_id,
                    [_message(f"{session_id}-new-a"), _message(f"{session_id}-new-b")],
                )
            before = {session_id: len(histories[session_id]) for session_id in changed}
            wire.requests.clear()

            # The tunnel fires this callback on every reconnect.
            await _on_tunnel_reconnect(runner_app.state.catch_up_scan)()

            print(f"CATCH-UP REQUESTS: total={len(wire.requests)} for {_SESSION_COUNT} sessions")
            assert len(wire.requests) == _BATCHES
            for session_id in changed:
                new_history = json.dumps(histories[session_id][before[session_id] :])
                assert new_history.index(f"{session_id}-new-a") < new_history.index(
                    f"{session_id}-new-b"
                )
                assert len(histories[session_id]) == before[session_id] + 2


async def test_catch_up_pages_sessions_past_the_page_limit_in_order(
    budget_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pages of two items: each session is read over several rounds and must still finish in order.
    monkeypatch.setattr(runner_app_module, "_CATCH_UP_PAGE_LIMIT", 2)
    store = budget_app.state.runner_router._conversation_store
    long_id, short_id = _seed_sessions(store, 2, 2)
    with _isolated_histories() as histories:
        async with _runner_on(budget_app) as (runner_app, wire):
            await _seed_history_and_cursors(runner_app, histories, [long_id, short_id])
            store.append(long_id, [_message(f"long-{index}") for index in range(5)])
            store.append(short_id, [_message(f"short-{index}") for index in range(3)])
            wire.batch_item_counts.clear()

            await runner_app.state.catch_up_scan()

            print(f"CATCH-UP BATCH ITEMS: {wire.batch_item_counts}")
            assert len(wire.batch_item_counts) > 1
            assert _texts_in_order(histories[long_id], r"long-(\d+)") == list(range(5))
            assert _texts_in_order(histories[short_id], r"short-(\d+)") == list(range(3))


async def test_catch_up_route_statement_count_is_flat_in_session_count(
    budget_app: FastAPI, db_uri: str
) -> None:
    # Cursor resolution and the item read are fixed statements; session count must not add more.
    store = budget_app.state.runner_router._conversation_store
    server_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=budget_app),
        base_url="http://server",
        headers={RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN},
    )

    async def statements_for(session_ids: list[str], first_item_ids: dict[str, str]) -> int:
        body = {
            "sessions": [
                {"session_id": session_id, "after": first_item_ids[session_id]}
                for session_id in session_ids
            ],
            "limit": 100,
        }
        with recorded_statements(db_uri) as statements:
            response = await server_client.post(_CATCH_UP_PATH, json=body)
        assert response.status_code == 200, response.text
        assert len(response.json()["sessions"]) == len(session_ids)
        print(f"ROUTE RESPONSE BYTES: {len(response.content)} for {len(session_ids)} items")
        return len(statements)

    try:
        counts = {}
        for count in (3, 33):
            session_ids = _seed_sessions(store, count, 2)
            first_item_ids = {
                session_id: store.list_items(session_id, limit=1).data[0].id
                for session_id in session_ids
            }
            counts[count] = await statements_for(session_ids, first_item_ids)
        print(f"ROUTE STATEMENTS PER BATCH: {counts}")
        assert len(set(counts.values())) == 1
    finally:
        await server_client.aclose()


async def test_catch_up_request_reads_at_most_the_cap_plus_one_row_per_session(
    budget_app: FastAPI, db_uri: str
) -> None:
    # 33 sessions with deep backlogs: one request reads at most one page plus one probe row each.
    store = budget_app.state.runner_router._conversation_store
    session_ids = _seed_sessions(store, 33, 110)
    server_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=budget_app),
        base_url="http://server",
        headers={RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN},
    )
    engine = get_or_create_engine(db_uri)
    rows_read: list[int] = []

    def count_rows(connection, cursor, statement, parameters, context, executemany) -> None:
        # The union returns every row it names, so counting it with the same parameters is exact.
        if "catch_up_rows" in statement:
            counter = connection.connection.cursor()
            counter.execute(f"SELECT COUNT(*) FROM ({statement})", parameters)
            rows_read.append(counter.fetchone()[0])

    sa.event.listen(engine, "before_cursor_execute", count_rows)
    try:
        body = {"sessions": [{"session_id": sid} for sid in session_ids], "limit": 200}
        response = await server_client.post(_CATCH_UP_PATH, json=body)
    finally:
        sa.event.remove(engine, "before_cursor_execute", count_rows)
        await server_client.aclose()
    assert response.status_code == 200, response.text
    returned = sum(len(entry["data"]) for entry in response.json()["sessions"])
    bound = len(session_ids) * (body["limit"] + 1)
    print(f"ROWS READ: {rows_read} returned={returned} bound={bound}")
    assert len(rows_read) == 1
    assert rows_read[0] <= bound
    assert returned <= bound - len(session_ids)


async def test_a_trailing_user_input_restarts_its_turn_at_once_after_the_catch_up_read(
    budget_app: FastAPI,
) -> None:
    # The restart starts inside the scan, before the event loop yields, so it is visible on return.
    store = budget_app.state.runner_router._conversation_store
    [session_id] = _seed_sessions(store, 1, 2)
    with _isolated_histories() as histories:
        async with _runner_on(budget_app) as (runner_app, _wire):
            histories[session_id] = []
            await runner_app.state.catch_up_scan()
            store.append(
                session_id,
                [
                    NewConversationItem(
                        type="message",
                        response_id="resp_catch_up_user",
                        data=MessageData(
                            role="user", content=[{"type": "input_text", "text": "hello again"}]
                        ),
                    )
                ],
            )
            await runner_app.state.catch_up_scan()
            assert session_id in runner_app.state.active_turns


def _user(text: str) -> NewConversationItem:
    return NewConversationItem(
        type="message",
        response_id="resp_catch_up_user",
        data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
    )


async def test_a_transport_failure_between_pages_starts_no_extra_turn(
    budget_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first page ends with a user input whose answer is on the second page. A timeout on the
    # second page must not restart from the first page's prefix, so the answered input runs once.
    monkeypatch.setattr(runner_app_module, "_CATCH_UP_PAGE_LIMIT", 1)
    store = budget_app.state.runner_router._conversation_store
    [session_id] = _seed_sessions(store, 1, 2)

    async def time_out_second_page(wire: _Wire) -> None:
        if wire.posts == 2:
            raise httpx.ReadTimeout("second page timed out")

    with _isolated_histories() as histories:
        async with _runner_on(budget_app, on_post=time_out_second_page) as (runner_app, wire):
            await _seed_history_and_cursors(runner_app, histories, [session_id])
            store.append(session_id, [_user("question"), _message("answer")])
            wire.posts = 0

            await runner_app.state.catch_up_scan()

            texts = json.dumps(histories[session_id])
            assert texts.count("question") == 1
            assert texts.count("answer") == 1
            assert session_id not in runner_app.state.active_turns


async def test_a_finished_session_restarts_while_another_sessions_next_page_is_held(
    budget_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The finished session's turn starts while the other session's second page is still held.
    monkeypatch.setattr(runner_app_module, "_CATCH_UP_PAGE_LIMIT", 2)
    store = budget_app.state.runner_router._conversation_store
    done_id, busy_id = _seed_sessions(store, 2, 2)
    reached, release = asyncio.Event(), asyncio.Event()

    async def hold_second_round(wire: _Wire) -> None:
        if wire.posts == 2:
            reached.set()
            await release.wait()

    with _isolated_histories() as histories:
        async with _runner_on(budget_app, on_post=hold_second_round) as (runner_app, wire):
            await _seed_history_and_cursors(runner_app, histories, [done_id, busy_id])
            store.append(done_id, [_user("finished")])
            store.append(busy_id, [_message(f"busy-{index}") for index in range(5)])
            wire.posts = 0

            scan = asyncio.create_task(runner_app.state.catch_up_scan())
            await asyncio.wait_for(reached.wait(), timeout=10)
            assert done_id in runner_app.state.active_turns
            release.set()
            await scan
            assert _texts_in_order(histories[busy_id], r"busy-(\d+)") == list(range(5))


async def test_an_allow_listed_runner_is_served_by_the_access_check_alone(
    budget_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An allow-listed token names no runner, so the batch is not narrowed by binding; the item
    # read's access check decides, and both sessions are served in one request.
    allowed_token = "catch-up-allow-listed-token"
    budget_app.state.runner_tunnel_tokens = frozenset({allowed_token})
    store = budget_app.state.runner_router._conversation_store
    served = store.create_conversation(runner_id="runner_stable_local")
    store.append(served.id, [_message("served-0"), _message("served-1")])
    rebound = store.create_conversation(runner_id="runner_rebound_elsewhere")
    store.append(rebound.id, [_message("rebound-0"), _message("rebound-1")])
    session_ids = [served.id, rebound.id]
    with _isolated_histories() as histories:
        async with _runner_on(budget_app, token=allowed_token) as (runner_app, wire):
            await _seed_history_and_cursors(runner_app, histories, session_ids)
            store.append(served.id, [_message("served-new-0"), _message("served-new-1")])
            store.append(rebound.id, [_message("rebound-new-0"), _message("rebound-new-1")])
            wire.requests.clear()
            wire.posts = 0

            await runner_app.state.catch_up_scan()

            assert wire.posts == 1
            assert all(method == "POST" for method, _path in wire.requests)
            assert _texts_in_order(histories[served.id], r"served-new-(\d+)") == [0, 1]
            assert _texts_in_order(histories[rebound.id], r"rebound-new-(\d+)") == [0, 1]


async def test_a_cancelled_read_replays_its_buffered_pages_exactly_once(
    budget_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Page 1 is buffered while page 2 is held. Cancelling the read and reconnecting must replay
    # page 1 from the start, applied once, rather than skipping it.
    monkeypatch.setattr(runner_app_module, "_CATCH_UP_PAGE_LIMIT", 1)
    store = budget_app.state.runner_router._conversation_store
    [session_id] = _seed_sessions(store, 1, 2)
    reached, never, armed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hold_second_page(wire: _Wire) -> None:
        if armed.is_set() and wire.posts == 2:
            reached.set()
            await never.wait()

    with _isolated_histories() as histories:
        async with _runner_on(budget_app, on_post=hold_second_page) as (runner_app, wire):
            await _seed_history_and_cursors(runner_app, histories, [session_id])
            store.append(session_id, [_message(f"n-{index}") for index in range(3)])
            wire.posts = 0
            armed.set()
            scan = asyncio.create_task(runner_app.state.catch_up_scan())
            await asyncio.wait_for(reached.wait(), timeout=10)
            scan.cancel()
            with pytest.raises(asyncio.CancelledError):
                await scan

            await runner_app.state.catch_up_scan()

            assert _texts_in_order(histories[session_id], r"n-(\d+)") == [0, 1, 2]


async def test_a_stale_cursor_skips_only_its_own_session(budget_app: FastAPI) -> None:
    # One session's cursor names no item of its own. Only that session is skipped; the rest serve.
    store = budget_app.state.runner_router._conversation_store
    session_ids = _seed_sessions(store, 3, 2)
    body = {
        "sessions": [
            {"session_id": session_ids[0]},
            {"session_id": session_ids[1], "after": uuid.uuid4().hex},
            {"session_id": session_ids[2]},
        ],
        "limit": 100,
    }
    server_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=budget_app), base_url="http://server"
    )
    try:
        response = await server_client.post(
            _CATCH_UP_PATH, json=body, headers={RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}
        )
    finally:
        await server_client.aclose()
    assert response.status_code == 200, response.text
    served = {entry["session_id"]: entry["data"] for entry in response.json()["sessions"]}
    assert response.json()["skipped"] == [session_ids[1]]
    assert set(served) == {session_ids[0], session_ids[2]}
    assert all(len(data) == 2 for data in served.values())


async def test_an_allow_listed_batch_reads_a_session_named_in_another_uuid_spelling(
    budget_app: FastAPI,
) -> None:
    # The persisted session is read under its dashed, uppercase spelling, and the entry keeps it.
    allowed_token = "catch-up-spelling-token"
    budget_app.state.runner_tunnel_tokens = frozenset({allowed_token})
    store = budget_app.state.runner_router._conversation_store
    [session_id] = _seed_sessions(store, 1, 2)
    spelled = str(uuid.UUID(hex=session_id)).upper()
    server_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=budget_app), base_url="http://server"
    )
    try:
        response = await server_client.post(
            _CATCH_UP_PATH,
            json={"sessions": [{"session_id": spelled}], "limit": 100},
            headers={RUNNER_TUNNEL_TOKEN_HEADER: allowed_token},
        )
    finally:
        await server_client.aclose()
    assert response.status_code == 200, response.text
    [entry] = response.json()["sessions"]
    assert entry["session_id"] == spelled
    assert len(entry["data"]) == 2
    assert response.json()["skipped"] == []


async def test_an_empty_cursor_reads_from_the_start_as_the_item_read_does(
    budget_app: FastAPI,
) -> None:
    # The item read treats an empty ``after`` as no cursor; the batch must serve the same items.
    store = budget_app.state.runner_router._conversation_store
    [session_id] = _seed_sessions(store, 1, 2)
    server_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=budget_app), base_url="http://server"
    )
    try:
        response = await server_client.post(
            _CATCH_UP_PATH,
            json={"sessions": [{"session_id": session_id, "after": ""}], "limit": 100},
            headers={RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN},
        )
    finally:
        await server_client.aclose()
    assert response.status_code == 200, response.text
    assert response.json()["skipped"] == []
    [entry] = response.json()["sessions"]
    assert len(entry["data"]) == 2
