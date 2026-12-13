"""``GET /v1/sessions/{id}`` sends the bytes FastAPI's ``jsonable_encoder`` path sent.

The snapshot is serialized with ``model_dump_json`` instead of FastAPI's Python
encoder. These tests capture the model the route serializes and pin that a
session with every kind of committed item, escaped and non-ASCII text, labels and
priced usage comes back byte for byte as ``JSONResponse(jsonable_encoder(...))``
rendered it, and pin the two places the wire form differs: keys starting with
``_sa``, which the old path dropped, and the spelling of some small floats.
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.responses import Response

from omnigent.entities.conversation import (
    FunctionCallData,
    FunctionCallOutputData,
    MessageData,
    NewConversationItem,
    ReasoningData,
)
from omnigent.server.routes._json_response import json_model_response
from omnigent.server.routes.sessions import routes_core
from omnigent.server.schemas import SessionResponse
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio

_WEB_CHAT_QUERY = {"include_items": "false", "include_liveness": "false", "include_usage": "false"}


def _old_bytes(model: BaseModel, *, sqlalchemy_safe: bool = False) -> bytes:
    """What a ``response_model=None`` route returning *model* sent: FastAPI's encoder path."""
    return bytes(
        JSONResponse(content=jsonable_encoder(model, sqlalchemy_safe=sqlalchemy_safe)).body
    )


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[BaseModel]:
    """Record every model the session route hands to the JSON encoder."""
    models: list[BaseModel] = []

    def recording(model: BaseModel, *, sub_response: Response | None = None) -> Response:
        models.append(model)
        return json_model_response(model, sub_response=sub_response)

    monkeypatch.setattr(routes_core, "json_model_response", recording)
    return models


async def _session_with_history(
    client: httpx.AsyncClient, db_uri: str, *, labels: dict[str, str], cost_usd: float
) -> str:
    """Create a session with one committed item of each kind, labels and priced usage."""
    agent = await create_test_agent(client, name="snapshot-bytes-agent")
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    session_id = str(created.json()["id"])
    store = SqlAlchemyConversationStore(db_uri)
    store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id="turn_1",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": 'Look at «α» — "quoted"\ttab ✓'}],
                ),
            ),
            NewConversationItem(
                type="reasoning",
                response_id="turn_1",
                data=ReasoningData(
                    agent="snapshot-bytes-agent",
                    summary=[{"type": "summary_text", "text": "Plan: read, then answer."}],
                ),
            ),
            NewConversationItem(
                type="function_call",
                response_id="turn_1",
                data=FunctionCallData(
                    agent="snapshot-bytes-agent",
                    name="sys_os_read",
                    arguments=json.dumps({"path": "src/déjà.py", "limit": 40}),
                    call_id="call_1",
                ),
            ),
            NewConversationItem(
                type="function_call_output",
                response_id="turn_1",
                data=FunctionCallOutputData(
                    call_id="call_1", output="line one\nline two \\ back <tag> & ü\n" * 50
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="turn_1",
                data=MessageData(
                    role="assistant",
                    agent="snapshot-bytes-agent",
                    content=[{"type": "output_text", "text": "Done: 2 files, résumé attached."}],
                ),
            ),
        ],
    )
    store.set_labels(session_id, labels)
    store.set_session_usage(
        session_id,
        {
            "input_tokens": 1200,
            "output_tokens": 340,
            "total_tokens": 1540,
            "total_cost_usd": cost_usd,
        },
    )
    return session_id


@pytest.mark.parametrize("query", [{}, _WEB_CHAT_QUERY], ids=["default", "web-chat"])
async def test_session_snapshot_matches_the_jsonable_encoder_bytes(
    client: httpx.AsyncClient, db_uri: str, served: list[BaseModel], query: dict[str, str]
) -> None:
    session_id = await _session_with_history(
        client,
        db_uri,
        labels={"note": 'tab\there, "quoted" \\ back', "équipe": "α"},
        cost_usd=0.4375,
    )
    resp = await client.get(f"/v1/sessions/{session_id}", params=query)
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["content-type"] == "application/json"
    (snapshot,) = served
    assert isinstance(snapshot, SessionResponse)
    assert resp.content == _old_bytes(snapshot, sqlalchemy_safe=True)
    body = resp.json()
    if not query:
        assert [item["type"] for item in body["items"]] == [
            "message",
            "reasoning",
            "function_call",
            "function_call_output",
            "message",
        ]
        # Assistant items name their agent under the ``model`` alias.
        assert body["items"][-1]["data"]["model"] == "snapshot-bytes-agent"
        assert body["total_cost_usd"] == 0.4375
    else:
        assert body["items"] == []


async def test_session_snapshot_keeps_label_keys_starting_with_sa(
    client: httpx.AsyncClient, db_uri: str, served: list[BaseModel]
) -> None:
    """A ``_sa``-prefixed label is sent now; ``jsonable_encoder`` dropped it."""
    session_id = await _session_with_history(
        client, db_uri, labels={"_sample": "kept", "other": "x"}, cost_usd=0.5
    )
    resp = await client.get(f"/v1/sessions/{session_id}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["labels"]["_sample"] == "kept"
    (snapshot,) = served
    assert resp.content == _old_bytes(snapshot, sqlalchemy_safe=False)
    assert b'"_sample"' not in _old_bytes(snapshot, sqlalchemy_safe=True)


async def test_session_snapshot_spells_some_small_floats_differently(
    client: httpx.AsyncClient, db_uri: str, served: list[BaseModel]
) -> None:
    """Some small floats are spelled differently; every value parses back the same."""
    session_id = await _session_with_history(client, db_uri, labels={}, cost_usd=1e-05)
    resp = await client.get(f"/v1/sessions/{session_id}")
    assert resp.status_code == 200, resp.text
    (snapshot,) = served
    old = _old_bytes(snapshot, sqlalchemy_safe=True)
    assert b'"total_cost_usd":0.00001,' in resp.content
    assert b'"total_cost_usd":1e-05,' in old
    assert resp.content.replace(b":0.00001,", b":1e-05,") == old
    assert json.loads(resp.content) == json.loads(old)


def test_non_finite_floats_are_sent_as_null_on_both_paths() -> None:
    """Both paths dump the model in JSON mode first, so NaN and infinity become ``null``."""
    snapshot = SessionResponse(
        id="conv_1",
        agent_id="agent_1",
        status="idle",
        created_at=1,
        todos=[{"progress": float("nan"), "eta": float("inf")}],
    )
    new = bytes(json_model_response(snapshot).body)
    assert new == _old_bytes(snapshot, sqlalchemy_safe=True)
    assert json.loads(new)["todos"] == [{"progress": None, "eta": None}]
