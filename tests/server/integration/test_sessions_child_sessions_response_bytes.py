"""The child-session listing sends the bytes FastAPI's ``jsonable_encoder`` path sent.

``GET /v1/sessions/{id}/child_sessions`` serializes its page with
``model_dump_json`` and builds each child's summary in a worker thread. These
tests pin that a mixed set of children (every title form, labels, previews,
statuses and errors, non-ASCII and escaped text) comes back byte for byte as
the ``jsonable_encoder`` and ``JSONResponse`` path rendered it.
"""

from __future__ import annotations

import json
import threading
from typing import Any

import httpx
import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.server.routes import sessions as sessions_module
from omnigent.server.routes._sessions import orchestration
from omnigent.server.schemas import ChildSessionSummary, PaginatedList
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio


def _jsonable_encoder_bytes(body: bytes) -> bytes:
    """Render a child-session page as the ``jsonable_encoder`` path did, ``_sa`` keys kept.

    FastAPI's encoder dropped every dict key starting with ``_sa`` by default (its
    SQLAlchemy-state guard), so a label such as ``_sample`` was missing from the
    listing even though the ``session.child_session.updated`` events carry it. The
    listing now keeps it, so the comparison does too.

    :param body: A ``child_sessions`` response body.
    :returns: What ``JSONResponse(jsonable_encoder(page, sqlalchemy_safe=False))``
        renders for the same page.
    """
    page = json.loads(body)
    rows = [ChildSessionSummary.model_validate(row) for row in page.pop("data")]
    encoded = jsonable_encoder(PaginatedList(data=rows, **page), sqlalchemy_safe=False)
    return bytes(JSONResponse(content=encoded).body)


async def _parent_with_mixed_children(client: httpx.AsyncClient, db_uri: str) -> str:
    """Create a parent session with one child of each kind of row; return its id."""
    agent = await create_test_agent(client, name="bytes-agent")
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    parent_id = str(created.json()["id"])
    store = SqlAlchemyConversationStore(db_uri)

    def child(title: str | None, parent: str = parent_id, **kwargs: Any) -> str:
        return store.create_conversation(
            kind="sub_agent", title=title, parent_conversation_id=parent, **kwargs
        ).id

    canonical = child("researcher:auth", agent_id=agent["id"])
    store.append(
        canonical,
        [
            NewConversationItem(
                type="message",
                response_id="seed",
                data=MessageData(
                    role="assistant",
                    agent="researcher",
                    content=[
                        {
                            "type": "output_text",
                            "text": 'Found it: "token" expires — déjà vu ✓\n\tline two',
                        }
                    ],
                ),
            )
        ],
    )
    child('ui:reviewer:Équipe "α"')
    child("legacy-untyped")
    labelled = child("planner:déjà-vu")
    store.set_labels(
        labelled,
        {
            "note": 'tab\there, "quoted" \\ back sep',
            "omnigent.pinned.someone": "1",
            "_sample": "kept",
        },
    )
    failed = child("builder:ci")
    store.set_labels(
        failed,
        {
            sessions_module._LAST_TASK_ERROR_CODE_LABEL_KEY: "required_terminal_exited",
            sessions_module._LAST_TASK_ERROR_MESSAGE_LABEL_KEY: "Terminal exited <unexpectedly>",
        },
    )
    closed = child("writer:docs")
    store.set_labels(closed, {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})
    running = child("tester:unit")
    sessions_module._session_status_cache[running] = "running"
    # A grandchild, so the subtree listing has a second level.
    child("helper:lint", parent=canonical)
    return parent_id


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 100},
        {"limit": 2},
        {"limit": 100, "order": "asc"},
        {"limit": 100, "descendants": "true"},
    ],
    ids=["one-level", "first-page", "ascending", "subtree"],
)
async def test_child_session_pages_match_the_jsonable_encoder_bytes(
    client: httpx.AsyncClient, db_uri: str, params: dict[str, Any]
) -> None:
    parent_id = await _parent_with_mixed_children(client, db_uri)
    try:
        resp = await client.get(f"/v1/sessions/{parent_id}/child_sessions", params=params)
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"] == "application/json"
        rows = resp.json()["data"]
        assert rows, "the page lists children"
        assert resp.content == _jsonable_encoder_bytes(resp.content)
        if params["limit"] == 100:
            assert {row["tool"] for row in rows} >= {
                "researcher",
                "reviewer",
                "legacy-untyped",
                "planner",
                "builder",
                "writer",
                "tester",
            }
            assert any(row["busy"] for row in rows)
            assert any(row["last_task_error"] for row in rows)
            assert any(row["last_message_preview"] for row in rows)
            # The child-session events carry this label, and now the listing does too.
            assert any(row["labels"].get("_sample") == "kept" for row in rows)
    finally:
        sessions_module._session_status_cache.clear()


async def test_child_summaries_are_built_off_the_event_loop(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_id = await _parent_with_mixed_children(client, db_uri)
    loop_thread = threading.get_ident()
    built_on: set[int] = set()
    build = orchestration._child_session_summary_from_conversation

    def recording_build(*args: Any, **kwargs: Any) -> ChildSessionSummary:
        built_on.add(threading.get_ident())
        return build(*args, **kwargs)

    monkeypatch.setattr(orchestration, "_child_session_summary_from_conversation", recording_build)
    try:
        resp = await client.get(f"/v1/sessions/{parent_id}/child_sessions", params={"limit": 100})
    finally:
        sessions_module._session_status_cache.clear()
    assert resp.status_code == 200, resp.text
    assert built_on, "the summaries were built"
    assert loop_thread not in built_on
