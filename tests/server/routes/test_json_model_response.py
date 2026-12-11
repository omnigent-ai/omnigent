"""
Unit tests for :func:`json_model_response`.

The helper replaces FastAPI's ``jsonable_encoder`` + ``JSONResponse`` path for
hot read routes. These tests pin its output to that legacy path: the same
parsed JSON, the same bytes for representative payloads, and the same
``application/json`` media type. They also pin header and status handling for
the injected sub-response that routes such as ``GET /v1/sessions/{id}`` use.
"""

from __future__ import annotations

import datetime
import json
from typing import Any

from fastapi import Response
from fastapi.encoders import jsonable_encoder

from omnigent.server.routes._json_response import json_model_response
from omnigent.server.schemas import PaginatedList, SessionResponse


def _legacy_body(model: Any) -> bytes:
    """Serialize like a ``response_model=None`` route: encoder, then JSONResponse."""
    return json.dumps(
        jsonable_encoder(model),
        ensure_ascii=False,
        allow_nan=False,
        indent=None,
        separators=(",", ":"),
    ).encode()


def _item_dicts() -> list[dict[str, Any]]:
    return [
        {
            "id": "msg_1",
            "response_id": "resp_1",
            "type": "message",
            "status": "completed",
            "created_at": 1753900000,
            "role": "user",
            "content": [{"type": "input_text", "text": 'héllo 🚀 \u2028 "quoted" \\ back'}],
        },
        {
            "id": "msg_2",
            "type": "function_call_output",
            "output": {"nested": [None, True, False, {"k": []}], "ratio": 0.25},
            "created_at": 1753900001,
        },
        {"id": "msg_3", "type": "message", "data": {}, "meta": {1: "int key"}},
    ]


def test_paginated_list_body_matches_jsonable_encoder_bytes() -> None:
    model = PaginatedList(data=_item_dicts(), first_id="msg_1", last_id="msg_3", has_more=True)

    response = json_model_response(model)

    assert response.body == _legacy_body(model)


def test_paginated_list_empty_page_matches_jsonable_encoder_bytes() -> None:
    model = PaginatedList(data=[])

    assert json_model_response(model).body == _legacy_body(model)


def test_datetime_values_render_like_jsonable_encoder() -> None:
    # jsonable_encoder dumps the model in JSON mode first, so datetimes keep
    # pydantic's rendering; the helper must not drift from it.
    stamp = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)
    model = PaginatedList(data=[{"at": stamp}])

    assert json_model_response(model).body == _legacy_body(model)


def test_session_response_body_matches_jsonable_encoder_bytes() -> None:
    model = SessionResponse(
        id="conv_abc123",
        agent_id="ag_abc123",
        agent_name="research-agent",
        status="idle",
        created_at=1753900000,
        title="debugging auth flow — ünïcode",
        labels={"team": "platform"},
        total_cost_usd=0.25,
        usage_by_model={},
    )

    assert json_model_response(model).body == _legacy_body(model)


def test_response_is_200_json_with_no_extra_headers_by_default() -> None:
    response = json_model_response(PaginatedList())

    assert response.status_code == 200
    assert response.media_type == "application/json"
    assert response.headers["content-type"] == "application/json"


def test_sub_response_headers_are_carried_over() -> None:
    sub_response = Response()
    sub_response.headers["Cache-Control"] = "no-store"

    response = json_model_response(PaginatedList(), sub_response=sub_response)

    assert response.headers["cache-control"] == "no-store"
    assert response.status_code == 200


def test_sub_response_status_code_is_used_when_set() -> None:
    sub_response = Response()
    sub_response.status_code = 203

    response = json_model_response(PaginatedList(), sub_response=sub_response)

    assert response.status_code == 203
